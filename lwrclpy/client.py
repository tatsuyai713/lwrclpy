import threading
import time
import weakref
from typing import Optional

import fastdds

from ._callback_queue import CallbackQueue
from .service import _ServicePublisher
from .subscription import Subscription, _sample_info_attr
from .qos import QoSProfile
from .typesupport import RegisteredType
from .utils import get_or_create_topic, resolve_service_type, service_topics
from .context import get_participant, is_shutdown, track_entity, untrack_entity
from .future import Future


# Legacy servers broadcast untagged replies to every client on the topic.
# Only local clients can be detected without request identities on the wire.
_reply_channels = weakref.WeakValueDictionary()
_channel_lock = threading.Lock()


class _ReplyChannel:
    def __init__(self):
        self.clients = weakref.WeakSet()
        self.sent = 0


class Client:
    """Match DDS replies to requests by writer identity and sequence number."""

    def __init__(
        self,
        service_type,
        service_name: str,
        qos_profile: QoSProfile,
        topic_prefix: str = "",
        *,
        enqueue_cb=None,
        context=None,
    ):
        self._context = context
        self._participant = context.get_participant() if context is not None else get_participant()
        self.srv_type = service_type
        self.srv_name = service_name
        self.qos_profile = qos_profile
        self._service_type = service_type
        self._service_name = service_name
        self._prefix = topic_prefix

        req_cls, res_cls, _req_pubsub, _res_pubsub = resolve_service_type(service_type)
        self._request_cls = req_cls
        self._response_cls = res_cls

        # Register types
        self._req_type_name = RegisteredType(req_cls).register(self._participant)
        self._res_type_name = RegisteredType(res_cls).register(self._participant)

        req_topic, res_topic = service_topics(service_name, topic_prefix)
        channel_key = (self._participant.get_domain_id(), res_topic)

        self._publisher = _ServicePublisher(
            self._participant,
            self._make_topic(req_topic, self._req_type_name),
            qos_profile,
            msg_ctor=self._request_cls,
        )
        self._lock = threading.Lock()
        self._pending = {}
        self._legacy = False
        # A canceled or detached request can still produce a DDS response.
        # Track a count, not futures or payloads, while awaiting legacy replies.
        self._unclaimed_replies = 0
        self._destroyed = False

        with _channel_lock:
            self._channel = _reply_channels.setdefault(channel_key, _ReplyChannel())
            self._channel.clients.add(self)
            self._seen = self._channel.sent
        self._callback_queue = None if enqueue_cb is not None else CallbackQueue()
        self._enqueue_cb = enqueue_cb if enqueue_cb is not None else self._callback_queue.enqueue
        try:
            self._subscription = Subscription(
                self._participant,
                self._make_topic(res_topic, self._res_type_name),
                qos_profile,
                self._on_response,
                self._response_cls,
                enqueue_cb=self._enqueue_cb,
            )
        except Exception:
            with _channel_lock:
                self._channel.clients.discard(self)
            self._publisher.destroy()
            if self._callback_queue is not None:
                self._callback_queue.close()
            raise

        # Track for proper cleanup
        if context is None:
            track_entity(self)
        else:
            context.track_entity(self)

    def _publish_request(self, request):
        # Count a broadcast before writing. Another client may receive it
        # immediately, or process it after the originating client is gone.
        with _channel_lock:
            self._channel.sent += 1
        try:
            return self._publisher.publish_sample(request)
        except Exception:
            with _channel_lock:
                self._channel.sent -= 1
            raise

    @property
    def service_name(self):
        return self._service_name

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.destroy()

    def _make_topic(self, name: str, type_name: str):
        # Publisher/Subscription expect Topic objects; reuse participant
        topic_obj, _ = get_or_create_topic(self._participant, name, type_name)
        return topic_obj

    def _context_ok(self):
        return self._context.ok() if self._context is not None else not is_shutdown()

    def _on_response(self, msg, info):
        related = _sample_info_attr(info._sample_info, "related_sample_identity")
        ambiguous = None
        with self._lock:
            if self._destroyed or not self._context_ok():
                return
            with _channel_lock:
                outstanding = self._channel.sent - self._seen
                if outstanding > 0:
                    self._seen += 1
                shared = len(self._channel.clients) > 1
            if related is None or related == fastdds.SampleIdentity.unknown() or None in self._pending:
                # An untagged reply could be for a canceled request even
                # when exactly one live future remains. Never guess.
                if not self._pending:
                    self._unclaimed_replies = max(0, self._unclaimed_replies - 1)
                    return
                self._legacy = True
                if len(self._pending) != 1 or self._unclaimed_replies or shared or outstanding > 1:
                    ambiguous, self._pending = self._pending, {}
                    self._unclaimed_replies += len(ambiguous) - 1
                else:
                    seq = next(iter(self._pending))
            else:
                seq = related.sequence_number().to64long()
                entry = self._pending.get(seq)
                if entry is None or entry[0].sample_identity() != related:
                    return
            if not ambiguous:
                _, future = self._pending.pop(seq)
        if ambiguous:
            for _, pending in ambiguous.values():
                pending.set_exception(RuntimeError("Cannot safely match an untagged service reply"))
        else:
            future.set_result(msg)

    def call(self, request, timeout_sec: Optional[float] = None, *, timeout=None):
        """Wait for a response while an executor handles incoming replies."""
        if timeout is not None:
            if timeout_sec is not None:
                raise TypeError("Specify only one of timeout and timeout_sec")
            timeout_sec = timeout
        future = self.call_async(request)
        if not future._event.wait(timeout_sec):
            future.cancel()
            raise TimeoutError(f"Service {self.service_name} did not respond")
        return future.result()

    def call_async(self, request) -> Future:
        """Send a request, registering it before any response can be dispatched."""
        if not isinstance(request, self._request_cls):
            raise TypeError(f"Expected {self._request_cls}, got {type(request)}")
        future = Future()
        with self._lock:
            if self._destroyed or not self._context_ok():
                raise RuntimeError("Client or context has been shut down")
            if self._legacy and self._pending:
                raise RuntimeError("This service only supports one pending request")
            try:
                params = self._publish_request(request)
            except Exception as exc:
                future.set_exception(exc)
                return future
            if params is None or params.sample_identity() == fastdds.SampleIdentity.unknown():
                self._legacy = True
                seq = None
            else:
                seq = params.sample_identity().sequence_number().to64long()
            if seq in self._pending:
                raise RuntimeError(f"Duplicate request sequence number {seq}")
            self._pending[seq] = (params, future)
            future.add_done_callback(lambda done: self._remove_if_pending(seq, done))
        return future

    def _remove_if_pending(self, seq, future):
        with self._lock:
            entry = self._pending.get(seq)
            if entry is not None and entry[1] is future:
                del self._pending[seq]
                self._unclaimed_replies += 1

    def get_pending_request(self, sequence_number):
        with self._lock:
            return self._pending[sequence_number][1]

    def remove_pending_request(self, future):
        with self._lock:
            for seq, (_, pending) in self._pending.items():
                if pending is future:
                    del self._pending[seq]
                    self._unclaimed_replies += 1
                    return

    def send_request(self, request):
        """Compatibility alias used by some examples."""
        if not isinstance(request, self._request_cls):
            raise TypeError(f"Expected {self._request_cls}, got {type(request)}")
        with self._lock:
            if self._destroyed or not self._context_ok():
                return False
            try:
                self._publish_request(request)
            except Exception:
                return False
            self._unclaimed_replies += 1
            return True

    def wait_for_service(self, timeout_sec: Optional[float] = None) -> bool:
        """Wait for the service to become available (rclpy compatible).
        
        This waits until both service directions are matched: our request
        publisher has a subscriber, and our response subscription has a
        publisher.
        
        :param timeout_sec: Maximum time to wait. If None, waits forever.
        :return: True if service is available, False if timeout.
        """
        deadline = None if timeout_sec is None else time.monotonic() + timeout_sec
        while self._context_ok():
            if self.service_is_ready():
                return True
            with self._lock:
                if self._destroyed:
                    return False
            remaining = 0.05 if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(remaining, 0.05))
        return False

    def service_is_ready(self) -> bool:
        """Check if the service is ready (rclpy compatible).
        
        Returns True when the request publisher has matched subscribers and
        the response subscription has matched publishers.
        """
        with self._lock:
            if self._destroyed or not self._context_ok():
                return False
        try:
            return (
                self._publisher.get_subscription_count() > 0
                and self._subscription.get_publisher_count() > 0
            )
        except Exception:
            return False

    def destroy(self):
        """Clean up client resources in the correct order."""
        with self._lock:
            if self._destroyed:
                return
            self._destroyed = True
            pending = self._pending
            self._pending = {}
        with _channel_lock:
            self._channel.clients.discard(self)
        if self._context is None:
            untrack_entity(self)
        else:
            self._context.untrack_entity(self)
        for _, future in pending.values():
            future.cancel()

        # Destroy subscription first (stop receiving)
        if hasattr(self, '_subscription') and self._subscription:
            try:
                self._subscription.destroy()
            except Exception:
                pass
            self._subscription = None
        
        # Then destroy publisher
        if hasattr(self, '_publisher') and self._publisher:
            try:
                self._publisher.destroy()
            except Exception:
                pass
            self._publisher = None

        if self._callback_queue is not None:
            self._callback_queue.close()
            self._callback_queue = None
