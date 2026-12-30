import asyncio
import concurrent.futures
import logging
import threading
import time
import uuid
from collections import deque
from enum import Enum
from typing import Callable, Optional

from ._async import run_coroutine

try:
    from action_msgs.msg import GoalStatusArray, GoalStatus
except Exception:  # pragma: no cover - optional dependency for ROS2 compatibility
    GoalStatusArray = None
    GoalStatus = None

from .future import Future
from .qos import QoSProfile
from .typesupport import RegisteredType
from .utils import (
    resolve_generated_type,
    resolve_action_type,
    resolve_name,
    get_or_create_topic,
    ACTION_PREFIX,
    env_int,
)
from .publisher import Publisher
from .subscription import Subscription


_logger = logging.getLogger(__name__)


class GoalResponse(Enum):
    REJECT = 0
    ACCEPT = 1


class CancelResponse(Enum):
    REJECT = 0
    ACCEPT = 1


_STATUS_UNKNOWN = 0
_STATUS_ACCEPTED = 1
_STATUS_EXECUTING = 2
_STATUS_CANCELING = 3
_STATUS_SUCCEEDED = 4
_STATUS_CANCELED = 5
_STATUS_ABORTED = 6
_RESULT_RETENTION_SEC = 900.0
_MAX_RETAINED_RESULTS = 1024

if GoalStatus is not None:
    for _name, _value in {
        "STATUS_UNKNOWN": _STATUS_UNKNOWN,
        "STATUS_ACCEPTED": _STATUS_ACCEPTED,
        "STATUS_EXECUTING": _STATUS_EXECUTING,
        "STATUS_CANCELING": _STATUS_CANCELING,
        "STATUS_SUCCEEDED": _STATUS_SUCCEEDED,
        "STATUS_CANCELED": _STATUS_CANCELED,
        "STATUS_ABORTED": _STATUS_ABORTED,
    }.items():
        if not hasattr(GoalStatus, _name):
            try:
                setattr(GoalStatus, _name, _value)
            except Exception:
                pass


def _swig_set(target, name, value):
    """Set a field on a (possibly SWIG) object using the method-based setter pattern.

    Raw SWIG objects use methods as getter/setter (e.g. obj.field() / obj.field(val))
    instead of Python properties, so plain setattr() only creates a Python attribute
    and never touches the underlying C++ data.  This helper calls the SWIG setter
    method when one exists, falling back to setattr() for plain Python objects.

    _MessageProxyInstance values are automatically unwrapped before calling the
    SWIG setter so that the C++ layer receives the raw SWIG instance.
    """
    # Unwrap _MessageProxyInstance to get raw SWIG instance
    raw_value = value
    if hasattr(value, '_instance'):
        raw_value = object.__getattribute__(value, '_instance')

    # Try SWIG setter: target.name(value)  or  target.name_(value)
    for n in (name, name + '_'):
        m = getattr(target, n, None)
        if m is not None and callable(m):
            try:
                m(raw_value)
                return
            except (TypeError, AttributeError):
                pass
            # For list → SWIG vector: get the vector, clear, push_back each item
            if isinstance(raw_value, (list, tuple)):
                try:
                    vec = m()  # getter returns the SWIG vector
                    if hasattr(vec, 'clear') and hasattr(vec, 'push_back'):
                        vec.clear()
                        for item in raw_value:
                            vec.push_back(item)
                        return
                except Exception:
                    pass

    # Fallback for plain Python objects
    try:
        setattr(target, name, raw_value)
    except Exception:
        pass


def _set_uuid(field, uid: uuid.UUID):
    data = list(uid.bytes)
    if hasattr(field, "uuid"):
        try:
            _swig_set(field, "uuid", data)
            return
        except Exception:
            pass
    try:
        for i, b in enumerate(data):
            field[i] = b
    except Exception:
        pass


def _uuid_bytes(field) -> bytes:
    if field is None:
        return b""
    if callable(field):
        try:
            field = field()
        except TypeError:
            return b""
    if hasattr(field, "uuid"):
        data = getattr(field, "uuid")
        # If uuid is a method, call it
        if callable(data):
            data = data()
        return bytes(int(x) & 0xFF for x in data)
    try:
        return bytes(int(x) & 0xFF for x in field)
    except Exception:
        return b""


def _copy_goal_id(goal_id_field):
    if goal_id_field is None:
        return None
    if callable(goal_id_field):
        try:
            goal_id_field = goal_id_field()
        except TypeError:
            return None
    try:
        new_field = goal_id_field.__class__()
    except Exception:
        new_field = type("GoalID", (), {})()
    if hasattr(goal_id_field, "uuid"):
        try:
            uuid_data = getattr(goal_id_field, "uuid")
            # If uuid is a method, call it
            if callable(uuid_data):
                uuid_data = uuid_data()
            _swig_set(new_field, "uuid", list(uuid_data))
            return new_field
        except Exception:
            pass
    try:
        for i, val in enumerate(goal_id_field):
            new_field[i] = val
    except Exception:
        pass
    return new_field


def _zero_stamp(msg):
    for attr in ("stamp", "goal_info", "goal_id"):
        target = getattr(msg, attr, None)
        if callable(target):
            try:
                target = target()
            except TypeError:
                pass
        if target is None:
            continue
        for sec_name, nsec_name in (("sec", "nanosec"), ("seconds", "nanoseconds")):
            if hasattr(target, sec_name) and hasattr(target, nsec_name):
                try:
                    _swig_set(target, sec_name, 0)
                    _swig_set(target, nsec_name, 0)
                except Exception:
                    pass
                return


def _register_type(participant, cls):
    resolved_cls = resolve_generated_type(cls)[1]
    return RegisteredType(resolved_cls).register(participant)


class _ServerGoalHandle:
    def __init__(self, server, goal_id, request):
        self.request = request
        self._server = server
        self._goal_id = goal_id
        self._active = True
        self._cancel_requested = False
        self._executing = False
        self._final_result = None
        self._final_status = None

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def is_cancel_requested(self) -> bool:
        return self._cancel_requested

    def _set_cancel_requested(self):
        self._cancel_requested = True
        try:
            self._server._set_status(self._goal_id, _STATUS_CANCELING)
        except Exception:
            pass

    def execute(self):
        if self._executing:
            return
        self._executing = True
        try:
            self._server._set_status(self._goal_id, _STATUS_EXECUTING)
        except Exception:
            pass
        self._server._start_execute(self)

    def publish_feedback(self, feedback_msg=None):
        self._server._publish_feedback(self._goal_id, feedback_msg)

    def succeed(self, result=None):
        if not self._active:
            return
        self._active = False
        # Store result for later (will be finalized when execute_callback returns)
        self._final_result = result
        self._final_status = _STATUS_SUCCEEDED

    def abort(self, result=None):
        if not self._active:
            return
        self._active = False
        # Store result for later (will be finalized when execute_callback returns)
        self._final_result = result
        self._final_status = _STATUS_ABORTED

    def canceled(self, result=None):
        if not self._active:
            return
        self._active = False
        # Store result for later (will be finalized when execute_callback returns)
        self._final_result = result
        self._final_status = _STATUS_CANCELED


class ActionServer:
    """ActionServer with ROS2-like topic behavior."""

    def __init__(
        self,
        node,
        action_type,
        action_name: str,
        execute_callback: Callable,
        *,
        goal_callback: Optional[Callable] = None,
        cancel_callback: Optional[Callable] = None,
        handle_accepted_callback: Optional[Callable] = None,
        callback_group=None,
        fast_callback: bool = False,
        expose_fields: Optional[bool] = None,
    ):
        self._participant = node._participant
        self._node = node
        self._callback_group = self._node._resolve_callback_group(callback_group)
        self._node._register_entity_callback_group(self, self._callback_group)
        self._execute_callback = execute_callback
        self._goal_callback = goal_callback
        self._cancel_callback = cancel_callback
        self._handle_accepted_callback = handle_accepted_callback
        self._expose_fields = (not fast_callback) if expose_fields is None else bool(expose_fields)
        self._lock = threading.Lock()
        self._goal_handles: dict[bytes, _ServerGoalHandle] = {}
        # map goal_id bytes -> (status_code, result_obj, goal_id_copy, completed_at)
        self._results: dict[bytes, tuple[int, object | None, object | None, float]] = {}
        self._pending_result_requests: dict[bytes, float] = {}
        self._status_entries: dict[bytes, tuple[object, int]] = {}
        self._destroyed = False
        self._execute_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=env_int("LWRCLPY_ACTION_EXECUTOR_THREADS", 16, minimum=1),
            thread_name_prefix="lwrclpy-action",
        )

        types = resolve_action_type(action_type)
        self._goal_cls = types["goal"]
        self._result_cls = types["result"]
        self._feedback_cls = types["feedback"]
        self._feedback_msg_cls = types["feedback_msg"]
        self._send_goal_req_cls = types["send_goal_req"]
        self._send_goal_res_cls = types["send_goal_res"]
        self._get_result_req_cls = types["get_result_req"]
        self._get_result_res_cls = types["get_result_res"]
        self._cancel_req_cls = types["cancel_req"]
        self._cancel_res_cls = types["cancel_res"]

        # ROS2-like name resolution (absolute, relative, private) + DDS action prefix (ra/)
        resolved = resolve_name(action_name, node.get_namespace(), node.get_name()).lstrip("/")
        base_name = resolved if resolved.startswith(ACTION_PREFIX) else f"{ACTION_PREFIX}{resolved}"
        self._send_goal_topic = f"{base_name}/_action/send_goal"
        self._get_result_topic = f"{base_name}/_action/get_result"
        self._feedback_topic = f"{base_name}/_action/feedback"
        self._cancel_topic = f"{base_name}/_action/cancel_goal"
        self._status_topic = f"{base_name}/_action/status" if GoalStatusArray is not None else None

        qos = QoSProfile()
        self._send_goal_res_pub = Publisher(
            self._participant,
            self._create_topic(f"{self._send_goal_topic}Reply", _register_type(self._participant, self._send_goal_res_cls)),
            qos,
            msg_ctor=resolve_generated_type(self._send_goal_res_cls)[1],
        )
        self._get_result_res_pub = Publisher(
            self._participant,
            self._create_topic(f"{self._get_result_topic}Reply", _register_type(self._participant, self._get_result_res_cls)),
            qos,
            msg_ctor=resolve_generated_type(self._get_result_res_cls)[1],
        )
        self._feedback_pub = Publisher(
            self._participant,
            self._create_topic(self._feedback_topic, _register_type(self._participant, self._feedback_msg_cls)),
            qos,
            msg_ctor=resolve_generated_type(self._feedback_msg_cls)[1],
        )
        self._status_pub = None
        self._status_msg_ctor = None
        self._goal_status_ctor = None
        if self._status_topic and GoalStatusArray is not None and GoalStatus is not None:
            try:
                self._status_msg_ctor = resolve_generated_type(GoalStatusArray)[1]
                self._goal_status_ctor = resolve_generated_type(GoalStatus)[1]
                self._status_pub = Publisher(
                    self._participant,
                    self._create_topic(self._status_topic, _register_type(self._participant, GoalStatusArray)),
                    qos,
                    msg_ctor=self._status_msg_ctor,
                )
            except Exception:
                self._status_pub = None
                self._status_msg_ctor = None
                self._goal_status_ctor = None
        self._cancel_res_pub = Publisher(
            self._participant,
            self._create_topic(f"{self._cancel_topic}Reply", _register_type(self._participant, self._cancel_res_cls)),
            qos,
            msg_ctor=resolve_generated_type(self._cancel_res_cls)[1],
        )

        send_goal_req_ctor = resolve_generated_type(self._send_goal_req_cls)[1]
        get_result_req_ctor = resolve_generated_type(self._get_result_req_cls)[1]
        cancel_req_ctor = resolve_generated_type(self._cancel_req_cls)[1]

        def enqueue_action_callback(cb, msg):
            self._node._enqueue_callback(cb, msg, self)

        self._send_goal_sub = Subscription(
            self._participant,
            self._create_topic(f"{self._send_goal_topic}Request", _register_type(self._participant, self._send_goal_req_cls)),
            qos,
            self._on_send_goal,
            send_goal_req_ctor,
            enqueue_cb=enqueue_action_callback,
        )
        self._get_result_sub = Subscription(
            self._participant,
            self._create_topic(f"{self._get_result_topic}Request", _register_type(self._participant, self._get_result_req_cls)),
            qos,
            self._on_get_result,
            get_result_req_ctor,
            enqueue_cb=enqueue_action_callback,
        )
        self._cancel_sub = Subscription(
            self._participant,
            self._create_topic(f"{self._cancel_topic}Request", _register_type(self._participant, self._cancel_req_cls)),
            qos,
            self._on_cancel,
            cancel_req_ctor,
            enqueue_cb=enqueue_action_callback,
        )

        self._node.context.track_entity(self)

    def _create_topic(self, name: str, type_name: str):
        topic_obj, _ = get_or_create_topic(self._participant, name, type_name)
        return topic_obj

    def _publish_if_alive(self, publisher, msg) -> bool:
        with self._lock:
            if self._destroyed:
                return False
        try:
            publisher.publish(msg)
            return True
        except Exception:
            return False

    def _on_send_goal(self, request_msg):
        with self._lock:
            if self._destroyed:
                return
        goal_id = getattr(request_msg, "goal_id", None)
        goal_attr = getattr(request_msg, "goal", None)
        # If goal is callable, call it to get the actual message
        if callable(goal_attr):
            goal_msg = goal_attr()
        else:
            goal_msg = goal_attr
        if self._expose_fields:
            try:
                from .message_utils import expose_callable_fields
                expose_callable_fields(goal_msg)
            except Exception:
                pass
        key = _uuid_bytes(goal_id)
        accepted = True
        if self._goal_callback is not None:
            try:
                resp = self._goal_callback(goal_msg)
                accepted = resp == GoalResponse.ACCEPT
            except Exception:
                accepted = False

        response = self._send_goal_res_cls()
        try:
            _swig_set(response, "accepted", bool(accepted))
        except Exception:
            pass
        _zero_stamp(response)

        if accepted:
            handle = _ServerGoalHandle(self, _copy_goal_id(goal_id), goal_msg)
            with self._lock:
                if self._destroyed:
                    return
                self._goal_handles[key] = handle
            self._set_status(goal_id, _STATUS_ACCEPTED)
            if self._handle_accepted_callback:
                try:
                    self._handle_accepted_callback(handle)
                except Exception:
                    pass
            else:
                handle.execute()
        self._publish_if_alive(self._send_goal_res_pub, response)

    def _on_get_result(self, request_msg):
        goal_id = getattr(request_msg, "goal_id", None)
        key = _uuid_bytes(goal_id)
        publish_now = False
        with self._lock:
            if self._destroyed:
                return
            self._prune_results_locked(time.monotonic())
            if key in self._results:
                publish_now = True
            else:
                self._pending_result_requests[key] = time.monotonic()
        if publish_now:
            self._publish_result_for_goal(key)

    def _on_cancel(self, request_msg):
        response = self._cancel_res_cls()
        goal_info = getattr(request_msg, "goal_info", None)
        goal_id = getattr(goal_info, "goal_id", goal_info)
        key = _uuid_bytes(goal_id)
        with self._lock:
            if self._destroyed:
                return
            handle = self._goal_handles.get(key)
        allowed = False
        if handle and self._cancel_callback:
            try:
                allowed = self._cancel_callback(handle) == CancelResponse.ACCEPT
            except Exception:
                allowed = False
        elif handle:
            allowed = True
        if allowed and handle:
            handle._set_cancel_requested()
        try:
            if hasattr(response, "return_code"):
                _swig_set(response, "return_code", CancelResponse.ACCEPT.value if allowed else CancelResponse.REJECT.value)
        except Exception:
            pass
        self._publish_if_alive(self._cancel_res_pub, response)

    def _start_execute(self, goal_handle: _ServerGoalHandle):
        def _run():
            try:
                with self._lock:
                    if self._destroyed:
                        return
                result = self._execute_callback(goal_handle)
                # Check if result is a coroutine (handle async execute_callback)
                # Skip iscoroutine for SWIG objects (they're not hashable)
                try:
                    if asyncio.iscoroutine(result):
                        result = run_coroutine(result)
                except TypeError:
                    # Result is a SWIG object, not a coroutine
                    pass
                
                # Determine final result and status
                # Priority: returned result > final_result from succeed/abort/canceled
                final_result = result if result is not None else goal_handle._final_result
                final_status = goal_handle._final_status if goal_handle._final_status is not None else _STATUS_SUCCEEDED
                
                # Complete the goal with the final result
                if goal_handle.is_active:
                    goal_handle._active = False
                self._complete_goal(goal_handle._goal_id, final_result, final_status)
            except Exception:
                if goal_handle.is_active:
                    goal_handle._active = False
                self._complete_goal(goal_handle._goal_id, None, _STATUS_ABORTED)

        with self._lock:
            if self._destroyed:
                return
            executor = self._execute_pool
        try:
            executor.submit(_run)
        except RuntimeError:
            if goal_handle.is_active:
                goal_handle._active = False
            self._complete_goal(goal_handle._goal_id, None, _STATUS_ABORTED)

    def _publish_feedback(self, goal_id, feedback_msg=None):
        with self._lock:
            if self._destroyed:
                return
        msg = self._feedback_msg_cls()
        try:
            if hasattr(msg, "goal_id"):
                _swig_set(msg, "goal_id", _copy_goal_id(goal_id))
            if feedback_msg is not None:
                _swig_set(msg, "feedback", feedback_msg)
        except Exception:
            pass
        self._publish_if_alive(self._feedback_pub, msg)

    def _build_result_obj(self, result):
        """Build result object from provided result, copying attributes."""
        # Unwrap _MessageProxyInstance to access raw SWIG fields via dir()
        raw_result = result
        if hasattr(result, '_instance'):
            raw_result = object.__getattribute__(result, '_instance')
        result_obj = self._result_cls()
        # Also unwrap result_obj for direct SWIG setter access
        raw_result_obj = result_obj
        if hasattr(result_obj, '_instance'):
            raw_result_obj = object.__getattribute__(result_obj, '_instance')
        if raw_result is not None:
            from .message_utils import _get_field_names, _get_value, _copy_val, _assign
            for name in _get_field_names(type(raw_result)):
                val = _get_value(raw_result, name)
                if val is not None:
                    _assign(raw_result_obj, name, _copy_val(val))
        return result_obj

    def _complete_goal(self, goal_id, result, status_code):
        key = _uuid_bytes(goal_id)
        result_obj = self._build_result_obj(result)
        goal_id_copy = _copy_goal_id(goal_id)
        with self._lock:
            if self._destroyed:
                return
            now = time.monotonic()
            self._prune_results_locked(now)
            self._results[key] = (status_code, result_obj, goal_id_copy, now)
            self._goal_handles.pop(key, None)
            publish_now = key in self._pending_result_requests
        self._set_status(goal_id, status_code)
        if publish_now:
            self._publish_result_for_goal(key)

    def _publish_result_for_goal(self, key: bytes):
        entry = None
        with self._lock:
            if self._destroyed:
                return
            self._prune_results_locked(time.monotonic())
            entry = self._results.get(key)
            if entry is None:
                return
            status, result_obj, goal_id_copy, _completed_at = entry
            self._results.pop(key, None)
            self._pending_result_requests.pop(key, None)
        res_msg = self._get_result_res_cls()
        try:
            if hasattr(res_msg, "status"):
                _swig_set(res_msg, "status", status)
            if hasattr(res_msg, "result") and result_obj is not None:
                _swig_set(res_msg, "result", result_obj)
            if hasattr(res_msg, "goal_id"):
                _swig_set(res_msg, "goal_id", _copy_goal_id(goal_id_copy))
        except Exception:
            pass
        if not self._publish_if_alive(self._get_result_res_pub, res_msg):
            return
        if status in (_STATUS_SUCCEEDED, _STATUS_ABORTED, _STATUS_CANCELED):
            self._clear_status_entry(key)

    def _prune_results_locked(self, now: float) -> None:
        stale_results = [
            key for key, (_status, _result, _goal_id, completed_at) in self._results.items()
            if now - completed_at > _RESULT_RETENTION_SEC
        ]
        for key in stale_results:
            self._results.pop(key, None)
            self._pending_result_requests.pop(key, None)
            self._status_entries.pop(key, None)

        stale_requests = [
            key for key, requested_at in self._pending_result_requests.items()
            if now - requested_at > _RESULT_RETENTION_SEC
        ]
        for key in stale_requests:
            self._pending_result_requests.pop(key, None)

        while len(self._results) > _MAX_RETAINED_RESULTS:
            oldest = min(self._results, key=lambda key: self._results[key][3])
            self._results.pop(oldest, None)
            self._pending_result_requests.pop(oldest, None)
            self._status_entries.pop(oldest, None)

    def _set_status(self, goal_id, status_code: int):
        if self._status_pub is None or goal_id is None:
            return
        key = _uuid_bytes(goal_id)
        goal_id_copy = _copy_goal_id(goal_id)
        with self._lock:
            if self._destroyed:
                return
            existing = self._status_entries.get(key)
            if existing is not None:
                goal_id_copy = existing[0]
            self._status_entries[key] = (goal_id_copy, status_code)
            snapshot = list(self._status_entries.values())
        self._publish_status_snapshot(snapshot)

    def _clear_status_entry(self, key: bytes):
        if self._status_pub is None:
            return
        with self._lock:
            if self._destroyed:
                return
            removed = self._status_entries.pop(key, None)
            snapshot = list(self._status_entries.values()) if removed is not None else None
        if removed is not None and snapshot is not None:
            self._publish_status_snapshot(snapshot)

    def _publish_status_snapshot(self, entries):
        if self._status_pub is None or self._status_msg_ctor is None or self._goal_status_ctor is None:
            return
        with self._lock:
            if self._destroyed:
                return
        try:
            msg = self._status_msg_ctor()
        except Exception:
            return
        _zero_stamp(msg)
        status_list = []
        for goal_id_copy, status_code in entries:
            try:
                status_msg = self._goal_status_ctor()
            except Exception:
                continue
            try:
                goal_info = getattr(status_msg, "goal_info", None)
                if callable(goal_info):
                    goal_info = goal_info()
                if goal_info is not None and hasattr(goal_info, "goal_id"):
                    _swig_set(goal_info, "goal_id", _copy_goal_id(goal_id_copy))
                elif hasattr(status_msg, "goal_id"):
                    _swig_set(status_msg, "goal_id", _copy_goal_id(goal_id_copy))
                if hasattr(status_msg, "status"):
                    _swig_set(status_msg, "status", status_code)
            except Exception:
                pass
            status_list.append(status_msg)
        try:
            _swig_set(msg, "status_list", status_list)
        except Exception:
            pass
        self._publish_if_alive(self._status_pub, msg)

    def destroy(self):
        self._node.context.untrack_entity(self)
        try:
            self._node._unregister_entity_callback_group(self)
        except Exception:
            pass
        with self._lock:
            if self._destroyed:
                return
            self._destroyed = True
            execute_pool = self._execute_pool
            self._goal_handles.clear()
            self._results.clear()
            self._pending_result_requests.clear()
            self._status_entries.clear()
        try:
            execute_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            _logger.debug("Action execute pool shutdown failed", exc_info=True)
        for pub in (
            self._send_goal_res_pub,
            self._get_result_res_pub,
            self._feedback_pub,
            self._status_pub,
            self._cancel_res_pub,
        ):
            if not pub:
                continue
            try:
                pub.destroy()
            except Exception:
                pass
        for sub in (self._send_goal_sub, self._get_result_sub, self._cancel_sub):
            if not sub:
                continue
            try:
                sub.destroy()
            except Exception:
                pass


class ClientGoalHandle:
    """Goal handle for working with Action Clients (rclpy compatible)."""
    
    def __init__(self, client, goal_id, goal_response=None):
        self._client = client
        self._goal_id = goal_id
        self._goal_response = goal_response
        self._accepted = False
        self._status = _STATUS_UNKNOWN

    def __eq__(self, other):
        if not isinstance(other, ClientGoalHandle):
            return False
        return _uuid_bytes(self._goal_id) == _uuid_bytes(other._goal_id)

    def __ne__(self, other):
        if not isinstance(other, ClientGoalHandle):
            return True
        return _uuid_bytes(self._goal_id) != _uuid_bytes(other._goal_id)

    def __repr__(self) -> str:
        return f'ClientGoalHandle <accepted={self.accepted}, status={self.status}>'

    @property
    def goal_id(self):
        """Get the goal ID (rclpy compatible)."""
        return self._goal_id

    @property
    def accepted(self) -> bool:
        """Check if the goal was accepted."""
        return self._accepted

    @property
    def status(self) -> int:
        """Get the goal status."""
        return self._status

    def _set_accepted(self, accepted: bool):
        self._accepted = accepted
        if accepted:
            self._status = _STATUS_ACCEPTED

    def _set_status(self, status: int):
        self._status = status

    def get_result(self):
        """Request the result and wait for it (blocking, rclpy compatible).
        
        Do not call this method in a callback or a deadlock may occur.
        """
        import threading
        event = threading.Event()
        result_holder = [None]
        exception_holder = [None]
        
        def on_done(future):
            try:
                result_holder[0] = future.result()
            except BaseException as exc:
                exception_holder[0] = exc
            finally:
                event.set()
        
        future = self.get_result_async()
        future.add_done_callback(on_done)
        event.wait()
        if exception_holder[0] is not None:
            raise exception_holder[0]
        return result_holder[0]

    def get_result_async(self) -> Future:
        """Asynchronously request the goal result (rclpy compatible)."""
        return self._client._request_result(self._goal_id)

    def cancel_goal(self):
        """Send a cancel request and wait for response (blocking, rclpy compatible).
        
        Do not call this method in a callback or a deadlock may occur.
        """
        import threading
        event = threading.Event()
        result_holder = [None]
        exception_holder = [None]
        
        def on_done(future):
            try:
                result_holder[0] = future.result()
            except BaseException as exc:
                exception_holder[0] = exc
            finally:
                event.set()
        
        future = self.cancel_goal_async()
        future.add_done_callback(on_done)
        event.wait()
        if exception_holder[0] is not None:
            raise exception_holder[0]
        return result_holder[0]

    def cancel_goal_async(self) -> Future:
        """Asynchronously request for the goal to be canceled (rclpy compatible)."""
        return self._client._request_cancel(self._goal_id)


class ActionClient:
    """ActionClient mirroring rclpy API."""

    def __init__(self, node, action_type, action_name: str, *, callback_group=None,
                 fast_callback: bool = False, expose_fields: Optional[bool] = None):
        self._participant = node._participant
        self._node = node
        self._callback_group = self._node._resolve_callback_group(callback_group)
        self._node._register_entity_callback_group(self, self._callback_group)
        self._expose_fields = (not fast_callback) if expose_fields is None else bool(expose_fields)
        self._lock = threading.Lock()
        self._feedback_callbacks: dict[bytes, Optional[Callable]] = {}
        self._send_goal_futures: dict[bytes, Future] = {}
        self._result_futures: dict[bytes, Future] = {}
        self._cancel_futures: dict[bytes, Future] = {}
        self._goal_handles: dict[bytes, ClientGoalHandle] = {}
        self._destroyed = False
        # Track pending requests in order (FIFO) since responses don't include goal_id
        self._pending_send_goal_keys = deque()
        self._pending_result_keys = deque()

        types = resolve_action_type(action_type)
        self._goal_cls = types["goal"]
        self._result_cls = types["result"]
        self._feedback_cls = types["feedback"]
        self._feedback_msg_cls = types["feedback_msg"]
        self._send_goal_req_cls = types["send_goal_req"]
        self._send_goal_res_cls = types["send_goal_res"]
        self._get_result_req_cls = types["get_result_req"]
        self._get_result_res_cls = types["get_result_res"]
        self._cancel_req_cls = types["cancel_req"]
        self._cancel_res_cls = types["cancel_res"]

        resolved = resolve_name(action_name, node.get_namespace(), node.get_name()).lstrip("/")
        base_name = resolved if resolved.startswith(ACTION_PREFIX) else f"{ACTION_PREFIX}{resolved}"
        self._send_goal_topic = f"{base_name}/_action/send_goal"
        self._get_result_topic = f"{base_name}/_action/get_result"
        self._feedback_topic = f"{base_name}/_action/feedback"
        self._cancel_topic = f"{base_name}/_action/cancel_goal"

        qos = QoSProfile()
        self._send_goal_pub = Publisher(
            self._participant,
            self._create_topic(f"{self._send_goal_topic}Request", _register_type(self._participant, self._send_goal_req_cls)),
            qos,
            msg_ctor=resolve_generated_type(self._send_goal_req_cls)[1],
        )
        self._get_result_pub = Publisher(
            self._participant,
            self._create_topic(f"{self._get_result_topic}Request", _register_type(self._participant, self._get_result_req_cls)),
            qos,
            msg_ctor=resolve_generated_type(self._get_result_req_cls)[1],
        )
        self._cancel_pub = Publisher(
            self._participant,
            self._create_topic(f"{self._cancel_topic}Request", _register_type(self._participant, self._cancel_req_cls)),
            qos,
            msg_ctor=resolve_generated_type(self._cancel_req_cls)[1],
        )

        send_goal_res_ctor = resolve_generated_type(self._send_goal_res_cls)[1]
        get_result_res_ctor = resolve_generated_type(self._get_result_res_cls)[1]
        feedback_ctor = resolve_generated_type(self._feedback_msg_cls)[1]
        cancel_res_ctor = resolve_generated_type(self._cancel_res_cls)[1]

        def enqueue_action_callback(cb, msg):
            self._node._enqueue_callback(cb, msg, self)

        self._send_goal_res_sub = Subscription(
            self._participant,
            self._create_topic(f"{self._send_goal_topic}Reply", _register_type(self._participant, self._send_goal_res_cls)),
            qos,
            self._on_send_goal_response,
            send_goal_res_ctor,
            enqueue_cb=enqueue_action_callback,
        )
        self._result_sub = Subscription(
            self._participant,
            self._create_topic(f"{self._get_result_topic}Reply", _register_type(self._participant, self._get_result_res_cls)),
            qos,
            self._on_result_response,
            get_result_res_ctor,
            enqueue_cb=enqueue_action_callback,
        )
        self._feedback_sub = Subscription(
            self._participant,
            self._create_topic(self._feedback_topic, _register_type(self._participant, self._feedback_msg_cls)),
            qos,
            self._on_feedback,
            feedback_ctor,
            enqueue_cb=enqueue_action_callback,
        )
        self._cancel_res_sub = Subscription(
            self._participant,
            self._create_topic(f"{self._cancel_topic}Reply", _register_type(self._participant, self._cancel_res_cls)),
            qos,
            self._on_cancel_response,
            cancel_res_ctor,
            enqueue_cb=enqueue_action_callback,
        )

        self._node.context.track_entity(self)

    def _create_topic(self, name: str, type_name: str):
        topic_obj, _ = get_or_create_topic(self._participant, name, type_name)
        return topic_obj

    def wait_for_server(self, timeout_sec: Optional[float] = None) -> bool:
        """Wait for an action server to become available (rclpy compatible).
        
        This waits until the server's action endpoints are matched.
        
        :param timeout_sec: Maximum time to wait. If None, waits up to 10 seconds.
        :return: True if server is available, False if timeout.
        """
        if timeout_sec is None:
            timeout_sec = 10.0
        
        poll_interval = 0.05  # 50ms polling
        elapsed = 0.0
        
        while elapsed < timeout_sec:
            if self.server_is_ready():
                return True
            time.sleep(poll_interval)
            elapsed += poll_interval
        
        return self.server_is_ready()

    def server_is_ready(self) -> bool:
        """Check if the action server is ready (rclpy compatible).
        
        Returns True if the action request and response endpoints are matched.
        """
        return (
            self._send_goal_pub.get_subscription_count() > 0
            and self._get_result_pub.get_subscription_count() > 0
            and self._cancel_pub.get_subscription_count() > 0
            and self._send_goal_res_sub.get_publisher_count() > 0
            and self._result_sub.get_publisher_count() > 0
            and self._feedback_sub.get_publisher_count() > 0
            and self._cancel_res_sub.get_publisher_count() > 0
        )

    def send_goal(self, goal_msg, feedback_callback: Optional[Callable] = None):
        """Send a goal and wait for the result (blocking, rclpy compatible).
        
        Do not call this method in a callback or a deadlock may occur.
        
        :param goal_msg: The goal request message.
        :param feedback_callback: Optional callback for feedback messages.
        :return: The result response.
        """
        event = threading.Event()
        goal_handle_holder = [None]
        exception_holder = [None]
        
        def on_goal_done(future):
            try:
                goal_handle_holder[0] = future.result()
            except BaseException as exc:
                exception_holder[0] = exc
            finally:
                event.set()
        
        send_goal_future = self.send_goal_async(goal_msg, feedback_callback)
        send_goal_future.add_done_callback(on_goal_done)
        event.wait()
        if exception_holder[0] is not None:
            raise exception_holder[0]
        
        goal_handle = goal_handle_holder[0]
        if goal_handle is None or not goal_handle.accepted:
            return None
        
        return goal_handle.get_result()

    def send_goal_async(self, goal_msg, feedback_callback: Optional[Callable] = None, goal_uuid=None) -> Future:
        """Send a goal asynchronously (rclpy compatible).
        
        :param goal_msg: The goal request message.
        :param feedback_callback: Optional callback for feedback messages.
        :param goal_uuid: Optional goal UUID. If None, a random UUID is generated.
        :return: A Future that completes when the goal is accepted or rejected.
        """
        request = self._send_goal_req_cls()
        goal_id = getattr(request, "goal_id", None)
        # goal_id may be a SWIG getter method
        if callable(goal_id):
            goal_id = goal_id()
        if goal_id is None:
            try:
                goal_id = type("GoalID", (), {})()
                _swig_set(request, "goal_id", goal_id)
            except Exception:
                pass
        # Use provided goal_uuid or generate a new one
        if goal_uuid is not None:
            # If goal_uuid is provided, try to extract bytes from it
            if hasattr(goal_uuid, 'uuid'):
                uid_data = getattr(goal_uuid, 'uuid')
                if callable(uid_data):
                    uid_data = uid_data()
                uid = uuid.UUID(bytes=bytes(uid_data))
            elif isinstance(goal_uuid, uuid.UUID):
                uid = goal_uuid
            else:
                uid = uuid.uuid4()
        else:
            uid = uuid.uuid4()
        if goal_id is not None:
            _set_uuid(goal_id, uid)
        try:
            _swig_set(request, "goal", goal_msg)
        except Exception:
            pass
        key = _uuid_bytes(goal_id)
        future = Future()
        handle = ClientGoalHandle(self, _copy_goal_id(goal_id))
        handle._set_accepted(False)
        with self._lock:
            if self._destroyed:
                future.cancel()
                return future
            self._send_goal_futures[key] = future
            self._goal_handles[key] = handle
            self._pending_send_goal_keys.append(key)
            self._feedback_callbacks[key] = feedback_callback
        future.add_done_callback(lambda fut, key=key: self._cleanup_send_goal_future(key, fut))
        try:
            self._send_goal_pub.publish(request)
        except Exception as exc:
            with self._lock:
                self._send_goal_futures.pop(key, None)
                self._goal_handles.pop(key, None)
                self._feedback_callbacks.pop(key, None)
                try:
                    self._pending_send_goal_keys.remove(key)
                except ValueError:
                    pass
            future.set_exception(exc)
        return future

    def _cleanup_send_goal_future(self, key: bytes, future: Future) -> None:
        if not future.cancelled():
            return
        with self._lock:
            if self._send_goal_futures.get(key) is not future:
                return
            self._send_goal_futures.pop(key, None)
            self._goal_handles.pop(key, None)
            self._feedback_callbacks.pop(key, None)

    def _on_send_goal_response(self, msg):
        # SendGoal.Response does not include goal_id, so we match by order (FIFO)
        accepted = bool(getattr(msg, "accepted", True))
        future = None
        handle = None
        key = None
        with self._lock:
            if self._pending_send_goal_keys:
                key = self._pending_send_goal_keys.popleft()
                future = self._send_goal_futures.pop(key, None)
                handle = self._goal_handles.get(key)
                if not accepted:
                    self._goal_handles.pop(key, None)
                    self._feedback_callbacks.pop(key, None)
        if handle:
            handle._set_accepted(accepted)
        if future:
            future.set_result(handle)

    def _request_result(self, goal_id) -> Future:
        key = _uuid_bytes(goal_id)
        future = Future()
        with self._lock:
            if self._destroyed:
                future.cancel()
                return future
            self._result_futures[key] = future
            self._pending_result_keys.append(key)
        future.add_done_callback(lambda fut, key=key: self._cleanup_result_future(key, fut))
        request = self._get_result_req_cls()
        request_goal_id = getattr(request, "goal_id", None)
        if callable(request_goal_id):
            request_goal_id = request_goal_id()
        try:
            if request_goal_id is not None:
                _set_uuid(request_goal_id, uuid.UUID(bytes=key))
            else:
                _swig_set(request, "goal_id", _copy_goal_id(goal_id))
        except Exception:
            pass
        try:
            self._get_result_pub.publish(request)
        except Exception as exc:
            with self._lock:
                self._result_futures.pop(key, None)
                try:
                    self._pending_result_keys.remove(key)
                except ValueError:
                    pass
            future.set_exception(exc)
        return future

    def _cleanup_result_future(self, key: bytes, future: Future) -> None:
        if not future.cancelled():
            return
        with self._lock:
            if self._result_futures.get(key) is not future:
                return
            self._result_futures.pop(key, None)
            self._feedback_callbacks.pop(key, None)
            self._goal_handles.pop(key, None)

    def _on_result_response(self, msg):
        # GetResult.Response does not include goal_id, so we match by order (FIFO)
        future = None
        key = None
        with self._lock:
            if self._pending_result_keys:
                key = self._pending_result_keys.popleft()
                future = self._result_futures.pop(key, None)
                self._feedback_callbacks.pop(key, None)
                self._goal_handles.pop(key, None)
        if future:
            # Expose callable fields for ROS 2 compatibility
            try:
                from .message_utils import expose_callable_fields, _ValueProxy
                if self._expose_fields:
                    expose_callable_fields(msg)
                result = getattr(msg, "result", None)
                if callable(result):
                    result = result()
                if result and self._expose_fields:
                    # If result is wrapped in _ValueProxy, unwrap it
                    if isinstance(result, _ValueProxy):
                        result = result()
                    expose_callable_fields(result)
                    # Re-wrap as _ValueProxy after exposing fields
                    try:
                        setattr(msg, "result", _ValueProxy(result))
                    except Exception:
                        pass
            except Exception:
                pass
            future.set_result(msg)

    def _request_cancel(self, goal_id) -> Future:
        key = _uuid_bytes(goal_id)
        future = Future()
        with self._lock:
            if self._destroyed:
                future.cancel()
                return future
            self._cancel_futures[key] = future
        future.add_done_callback(lambda fut, key=key: self._cleanup_cancel_future(key, fut))
        request = self._cancel_req_cls()
        goal_info = getattr(request, "goal_info", None)
        if callable(goal_info):
            goal_info = goal_info()
        if goal_info is not None:
            try:
                goal_info_id = getattr(goal_info, "goal_id", None)
                if callable(goal_info_id):
                    goal_info_id = goal_info_id()
                if goal_info_id is not None:
                    _set_uuid(goal_info_id, uuid.UUID(bytes=key))
                else:
                    _swig_set(goal_info, "goal_id", _copy_goal_id(goal_id))
            except Exception:
                pass
        else:
            try:
                _swig_set(request, "goal_id", _copy_goal_id(goal_id))
            except Exception:
                pass
        try:
            self._cancel_pub.publish(request)
        except Exception as exc:
            with self._lock:
                self._cancel_futures.pop(key, None)
            future.set_exception(exc)
        return future

    def _cleanup_cancel_future(self, key: bytes, future: Future) -> None:
        if not future.cancelled():
            return
        with self._lock:
            if self._cancel_futures.get(key) is future:
                self._cancel_futures.pop(key, None)

    def _on_cancel_response(self, msg):
        return_code = getattr(msg, "return_code", CancelResponse.REJECT.value)
        code = int(return_code)
        # Resolve all pending cancel futures
        with self._lock:
            futures = list(self._cancel_futures.values())
            self._cancel_futures.clear()
        for future in futures:
            future.set_result(code)

    def _on_feedback(self, msg):
        goal_id = getattr(msg, "goal_id", None)
        key = _uuid_bytes(goal_id)
        with self._lock:
            cb = self._feedback_callbacks.get(key)
        if cb:
            try:
                # Expose callable fields for ROS 2 compatibility
                from .message_utils import expose_callable_fields, _ValueProxy
                feedback = getattr(msg, "feedback", None)
                if feedback and self._expose_fields:
                    # If feedback is wrapped in _ValueProxy, unwrap it
                    if isinstance(feedback, _ValueProxy):
                        feedback = feedback()
                    expose_callable_fields(feedback)
                    # Re-wrap as _ValueProxy after exposing fields
                    try:
                        setattr(msg, "feedback", _ValueProxy(feedback))
                    except Exception:
                        pass
                cb(msg)
            except Exception:
                pass

    def destroy(self):
        self._node.context.untrack_entity(self)
        try:
            self._node._unregister_entity_callback_group(self)
        except Exception:
            pass
        with self._lock:
            if self._destroyed:
                return
            self._destroyed = True
            futures = (
                list(self._send_goal_futures.values())
                + list(self._result_futures.values())
                + list(self._cancel_futures.values())
            )
            self._send_goal_futures.clear()
            self._result_futures.clear()
            self._cancel_futures.clear()
            self._feedback_callbacks.clear()
            self._goal_handles.clear()
            self._pending_send_goal_keys.clear()
            self._pending_result_keys.clear()
        for future in futures:
            future.cancel()
        for pub in (self._send_goal_pub, self._get_result_pub, self._cancel_pub):
            try:
                pub.destroy()
            except Exception:
                pass
        for sub in (self._send_goal_res_sub, self._result_sub, self._feedback_sub, self._cancel_res_sub):
            try:
                sub.destroy()
            except Exception:
                pass
