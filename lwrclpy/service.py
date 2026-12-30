import inspect
import threading

from ._callback_queue import CallbackQueue
from .publisher import Publisher
from .subscription import Subscription
from .qos import QoSProfile
from .typesupport import RegisteredType
from .utils import get_or_create_topic, resolve_service_type, service_topics
from .context import get_participant, track_entity, untrack_entity


class _ServicePublisher(Publisher):
    publish_sample = Publisher._publish_sample


class Service:
    """Best-effort rclpy-like Service (one callback per request)."""

    def __init__(
        self, service_type, service_name: str, callback, qos_profile: QoSProfile,
        topic_prefix: str = "", *, enqueue_cb=None, context=None,
    ):
        self._context = context
        self._participant = context.get_participant() if context is not None else get_participant()
        self.srv_type = service_type
        self.srv_name = service_name
        self.qos_profile = qos_profile
        self._service_type = service_type
        self._service_name = service_name
        if not callable(callback):
            raise TypeError("Service callback must be callable")
        self.callback = callback
        self._prefix = topic_prefix
        self._destroyed = False
        self._lock = threading.Lock()

        req_cls, res_cls, _req_pubsub, _res_pubsub = resolve_service_type(service_type)
        self._request_cls = req_cls
        self._response_cls = res_cls

        # Register types
        self._req_type_name = RegisteredType(req_cls).register(self._participant)
        self._res_type_name = RegisteredType(res_cls).register(self._participant)

        req_topic, res_topic = service_topics(service_name, topic_prefix)

        self._response_pub = _ServicePublisher(
            self._participant,
            self._make_topic(res_topic, self._res_type_name),
            qos_profile,
            msg_ctor=self._response_cls,
        )

        self._callback_queue = None if enqueue_cb is not None else CallbackQueue()
        self._enqueue_cb = enqueue_cb if enqueue_cb is not None else self._callback_queue.enqueue
        try:
            self._request_sub = Subscription(
                self._participant,
                self._make_topic(req_topic, self._req_type_name),
                qos_profile,
                self._on_request,
                self._request_cls,
                enqueue_cb=self._enqueue_cb,
            )
        except Exception:
            self._response_pub.destroy()
            if self._callback_queue is not None:
                self._callback_queue.close()
            raise

        # Track for proper cleanup
        if context is None:
            track_entity(self)
        else:
            context.track_entity(self)

    def _on_request(self, msg, info):
        with self._lock:
            if self._destroyed or (self._context is not None and not self._context.ok()):
                return
        response = self._response_cls()
        result = self.callback(msg, response)
        if inspect.isawaitable(result):
            async def finish():
                value = await result
                self.send_response(response if value is None else value, info)
            # The subscription dispatcher runs coroutine callbacks.
            return finish()
        self.send_response(response if result is None else result, info)

    def send_response(self, response, header):
        if not isinstance(response, self._response_cls):
            raise TypeError(f"Expected {self._response_cls}, got {type(response)}")
        with self._lock:
            if self._destroyed or (self._context is not None and not self._context.ok()):
                return
            publisher = self._response_pub
        if not hasattr(header, "sample_identity"):
            raise TypeError("Expected a service request header with a sample identity")
        publisher.publish_sample(response, header.sample_identity)

    @property
    def service_name(self):
        return self._service_name

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.destroy()

    def _make_topic(self, name: str, type_name: str):
        topic_obj, _ = get_or_create_topic(self._participant, name, type_name)
        return topic_obj

    def destroy(self):
        """Clean up service resources in the correct order."""
        with self._lock:
            if self._destroyed:
                return
            self._destroyed = True

        # Untrack from global cleanup
        if self._context is None:
            untrack_entity(self)
        else:
            self._context.untrack_entity(self)
        
        # Destroy subscription first (stop receiving requests)
        if hasattr(self, '_request_sub') and self._request_sub:
            try:
                self._request_sub.destroy()
            except Exception:
                pass
            self._request_sub = None
        
        # Then destroy publisher
        if hasattr(self, '_response_pub') and self._response_pub:
            try:
                self._response_pub.destroy()
            except Exception:
                pass
            self._response_pub = None

        if self._callback_queue is not None:
            self._callback_queue.close()
            self._callback_queue = None
