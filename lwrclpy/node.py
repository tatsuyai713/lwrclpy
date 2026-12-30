import os
import threading
import time
from collections import deque
from copy import copy
from typing import Optional, List, Any

from .context import Context, get_default_context
from .logging import get_logger
from .parameters import Parameter, ParameterDescriptor, ParameterType, SetParametersResult, coerce_parameter
from .qos import QoSProfile
from .publisher import Publisher
from .subscription import Subscription
from .typesupport import RegisteredType
from .utils import (
    resolve_generated_type,
    get_or_create_topic,
    resolve_name,
    TOPIC_PREFIX,
    env_int,
)
from .client import Client
from .service import Service
from .clock import Clock, ClockType
from .guard_condition import GuardCondition
from .topic_endpoint_info import TopicEndpointInfo, TopicEndpointTypeEnum


def _patch_message_type_for_compat(msg_cls) -> None:
    try:
        from .compat import patch_message_class
        patch_message_class(msg_cls)
    except Exception:
        pass


# --- rclpy.Rate 相当（壁時計ベース） -----------------------------------------
class _WallRate:
    """ROS2 の rclpy.Rate に似せた壁時計ベースの Rate。
    - hz を指定（例: 10.0 なら 100ms 周期）
    - sleep() は次の周期まで待機し、ドリフトを補正
    - reset() で次周期基準を「現在」にリセット
    """

    __slots__ = ("_period_ns", "_next_ns")

    def __init__(self, hz: float):
        if hz <= 0:
            raise ValueError("rate hz must be > 0")
        self._period_ns = int(1e9 / float(hz))
        now = time.monotonic_ns()
        self._next_ns = now + self._period_ns

    def reset(self) -> None:
        """次の起床時刻を現在からにリセット。"""
        self._next_ns = time.monotonic_ns() + self._period_ns

    def sleep(self) -> None:
        """次の周期までスリープ。過剰遅延時は直ちに次周期を再設定して戻る（busy wait はしない）。"""
        now = time.monotonic_ns()
        # 既に次周期を過ぎている場合は、抜けるだけ（次基準を進めておく）
        if now >= self._next_ns:
            # どれだけ遅延していても「今から 1 周期後」を次基準にする（ドリフト補正）
            self._next_ns = now + self._period_ns
            return

        # 残り時間を sleep
        remaining_ns = self._next_ns - now
        time.sleep(remaining_ns / 1e9)

        # 次基準を 1 周期進める
        self._next_ns += self._period_ns


class Node:
    def __init__(
        self,
        name: Optional[str] = None,
        namespace: str = "",
        *,
        node_name: Optional[str] = None,
        context: Optional[Context] = None,
        allow_undeclared_parameters: bool = True,
        automatically_declare_parameters_from_overrides: bool = False,
        parameters: Optional[List[Parameter]] = None,
        parameter_overrides: Optional[List[Parameter]] = None,
    ):
        if (name is None) == (node_name is None):
            raise TypeError("Pass exactly one of node_name or name")
        self._name = node_name if node_name is not None else name
        self._namespace = "/" + (namespace or "").strip("/")
        self._pubsub_prefix = TOPIC_PREFIX  # ROS 2 DDS mapping: rt/<topic>
        self._service_prefix = ""  # rq/rr are applied in client/service helpers
        self._context = get_default_context() if context is None else context
        self._logger = get_logger(self.get_fully_qualified_name().strip("/").replace("/", "."))
        self._publishers: List[Publisher] = []
        self._subscriptions: List[Subscription] = []
        self._clients: List[Client] = []
        self._services: List[Service] = []
        self._action_servers: List[Any] = []
        self._action_clients: List[Any] = []
        self._timers: List[Any] = []
        self._guard_conditions: List[GuardCondition] = []
        self._destroyed = False
        self._callback_queue: deque = deque()
        self._callback_lock = threading.Lock()
        self._callback_queue_maxsize = env_int("LWRCLPY_NODE_CALLBACK_QUEUE_MAXSIZE", 0)
        self._callback_queue_drop_policy = os.environ.get("LWRCLPY_NODE_CALLBACK_DROP_POLICY", "drop_oldest")
        self._callback_drop_count = 0
        self._executor_wake_event = None  # set by Executor.add_node()
        self._type_cache = {}  # key: message classの完全修飾名 / module名
        self._parameters: dict[str, Parameter] = {}
        self._parameter_descriptors: dict[str, Any] = {}
        self._parameters_lock = threading.Lock()
        self._allow_undeclared_parameters = allow_undeclared_parameters
        self._parameter_overrides = {p.name: p for p in parameter_overrides or ()}
        self._clock = Clock(clock_type=ClockType.ROS_TIME, context=self.context)
        self._default_callback_group = None
        self._callback_groups: List[Any] = []
        self._entity_callback_groups: dict[Any, Any] = {}
        self._metadata_lock = threading.RLock()
        self._cuda_ipc_metadata_publishers: dict[str, Publisher] = {}
        self._metadata_subscriptions: dict[Subscription, list[Subscription]] = {}
        self._shm_metadata_publishers: dict[str, Publisher] = {}

        if parameters:
            self.declare_parameters("", parameters)
        if automatically_declare_parameters_from_overrides:
            for key, param in self._parameter_overrides.items():
                if not self.has_parameter(key):
                    self.declare_parameter(key, param.value, ParameterDescriptor(dynamic_typing=True))

        self.context.track_node(self)

    @property
    def context(self) -> Context:
        return self._context

    @property
    def _participant(self):
        self._raise_if_destroyed()
        return self.context.get_participant()

    def _cache_key(self, msg_cls):
        return f"{msg_cls.__module__}.{msg_cls.__name__}"

    def _raise_if_destroyed(self) -> None:
        if self._destroyed:
            raise RuntimeError("Node has been destroyed")

    def _track_entity(self, collection: list, entity) -> None:
        """Register an entity on the node, closing the create/destroy race.

        If destroy_node() ran while the entity was being constructed, tear the
        entity down instead of leaking a live DDS endpoint that destroy_node
        will never see.
        """
        with self._callback_lock:
            if not self._destroyed:
                collection.append(entity)
                return
        for method_name in ("destroy", "cancel", "close"):
            method = getattr(entity, method_name, None)
            if callable(method):
                try:
                    method()
                except Exception:
                    pass
                break
        raise RuntimeError("Node has been destroyed")

    def _resolve_topic_name(self, name: str, *, avoid_ros_namespace_conventions: bool = False) -> str:
        """Apply ROS 2 name resolution and DDS topic prefix (rt/)."""
        resolved = resolve_name(name, self._namespace, self._name).lstrip("/")
        if avoid_ros_namespace_conventions:
            # rclpy QoS flag: use the expanded name as the raw DDS topic name
            # (no rt/ prefix) for interop with non-ROS DDS endpoints.
            return resolved
        return f"{self._pubsub_prefix}{resolved}" if self._pubsub_prefix else resolved

    # ------------------- rclpy 風の Rate / sleep -------------------
    def create_rate(self, hz: float) -> _WallRate:
        """rclpy.create_rate に相当（Node メソッド版）。壁時計ベース。"""
        self._raise_if_destroyed()
        return _WallRate(hz)

    # 好みで使えるエイリアス（rclpy.rate(...) 風）
    def rate(self, hz: float) -> _WallRate:
        return self.create_rate(hz)

    def sleep(self, seconds: float) -> None:
        """rclpy の簡易 sleep に相当（壁時計の time.sleep）。"""
        if seconds <= 0:
            return
        time.sleep(float(seconds))

    # ------------------- Logger / Parameters / Namespace -------------
    def get_logger(self):
        return self._logger

    def get_namespace(self) -> str:
        return self._namespace if self._namespace else "/"

    def get_fully_qualified_name(self) -> str:
        ns = self.get_namespace().rstrip("/")
        return f"{ns}/{self._name}" if ns else f"/{self._name}"

    def get_clock(self) -> Clock:
        return self._clock

    def declare_parameter(self, name: str, value=None, descriptor=None, ignore_override: bool = False):
        """Store a parameter locally (best-effort rclpy compatibility)."""
        with self._parameters_lock:
            if name in self._parameters:
                raise ValueError(f"Parameter '{name}' is already declared")
            default = Parameter(name, value)
            descriptor = copy(descriptor) if descriptor is not None else ParameterDescriptor()
            descriptor.name = name
            if descriptor.type == ParameterType.NOT_SET:
                descriptor.type = default.type_
            param = default if ignore_override else self._parameter_overrides.get(name, default)
            validation = self._validate_parameter_update(param, descriptor)
            if not validation.successful:
                raise ValueError(validation.reason)
            self._parameters[name] = param
            self._parameter_descriptors[name] = descriptor
            return param

    def declare_parameters(self, namespace: str, parameters, ignore_override: bool = False):
        """Bulk declare with optional namespace prefix."""
        ns = namespace + "." if namespace else ""
        declared = []
        for p in parameters:
            if isinstance(p, Parameter):
                name, value, descriptor = p.name, p.value, None
            else:
                if len(p) == 1:
                    name, value, descriptor = p[0], None, None
                elif len(p) == 2:
                    name, value = p
                    descriptor = None
                elif len(p) == 3:
                    name, value, descriptor = p
                else:
                    raise TypeError("declare_parameters expects (name,), (name, value) or (name, value, descriptor) tuples")
            declared.append(self.declare_parameter(ns + name, value, descriptor=descriptor, ignore_override=ignore_override))
        return declared

    def has_parameter(self, name: str) -> bool:
        with self._parameters_lock:
            return name in self._parameters

    def get_parameter(self, name: str) -> Parameter:
        with self._parameters_lock:
            if name in self._parameters:
                return self._parameters[name]
        if self._allow_undeclared_parameters:
            return Parameter(name, ParameterType.NOT_SET)
        raise KeyError(f"Parameter '{name}' is not declared")

    def get_parameter_or(self, name: str, alternative_value=None):
        with self._parameters_lock:
            param = self._parameters.get(name)
        if param is not None and param.type_ != ParameterType.NOT_SET and param.value is not None:
            return param
        return Parameter(name) if alternative_value is None else alternative_value

    def get_parameters_by_prefix(self, prefix: str):
        key = prefix + "." if prefix else ""
        with self._parameters_lock:
            return {name[len(key):]: param for name, param in self._parameters.items()
                    if name.startswith(key)}

    def get_parameters(self, names) -> List[Parameter]:
        return [self.get_parameter(n) for n in names]

    def set_parameter(self, name: str, value) -> SetParametersResult:
        """Set a single parameter by name and value."""
        param = Parameter(name, value)
        results = self.set_parameters([param])
        return results[0] if results else SetParametersResult(False, "Failed to set parameter")

    def set_parameters(self, parameters) -> List[SetParametersResult]:
        """Set parameters from Parameter objects or (name, value) tuples."""
        results = []
        with self._parameters_lock:
            for p in parameters:
                param = coerce_parameter(p)
                if param.name not in self._parameters and not self._allow_undeclared_parameters:
                    results.append(SetParametersResult(False, f"Parameter '{param.name}' not declared"))
                    continue
                validation = self._validate_parameter_update(param, self._parameter_descriptors.get(param.name))
                if not validation.successful:
                    results.append(validation)
                    continue
                self._parameters[param.name] = param
                results.append(SetParametersResult(True, ""))
        return results

    def set_parameters_atomically(self, parameters) -> SetParametersResult:
        coerced = [coerce_parameter(p) for p in parameters]
        with self._parameters_lock:
            for param in coerced:
                if param.name not in self._parameters and not self._allow_undeclared_parameters:
                    return SetParametersResult(False, f"Parameter '{param.name}' not declared")
                validation = self._validate_parameter_update(param, self._parameter_descriptors.get(param.name))
                if not validation.successful:
                    return validation
            for param in coerced:
                self._parameters[param.name] = param
        return SetParametersResult(True, "")

    def describe_parameter(self, name: str):
        return self._parameter_descriptors.get(name)

    def describe_parameters(self, names):
        return [self.describe_parameter(name) for name in names]

    def _validate_parameter_update(self, param: Parameter, descriptor) -> SetParametersResult:
        if descriptor is None:
            return SetParametersResult(True, "")
        if getattr(descriptor, "read_only", False) and param.name in self._parameters:
            return SetParametersResult(False, f"Parameter '{param.name}' is read-only")

        expected_type = getattr(descriptor, "type", ParameterType.NOT_SET)
        try:
            expected_type = ParameterType(expected_type)
        except ValueError:
            return SetParametersResult(False, f"Invalid descriptor type for parameter '{param.name}'")
        if (not getattr(descriptor, "dynamic_typing", False)
                and expected_type != ParameterType.NOT_SET and param.type != expected_type):
            return SetParametersResult(False, f"Parameter '{param.name}' has type {param.type.name}; expected {expected_type.name}")

        if param.type == ParameterType.INTEGER:
            return self._validate_numeric_ranges(param.name, param.value, getattr(descriptor, "integer_range", ()))
        if param.type == ParameterType.DOUBLE:
            return self._validate_numeric_ranges(param.name, param.value, getattr(descriptor, "floating_point_range", ()))
        return SetParametersResult(True, "")

    @staticmethod
    def _validate_numeric_ranges(name: str, value, ranges) -> SetParametersResult:
        if value is None or not ranges:
            return SetParametersResult(True, "")
        for range_spec in ranges:
            low = getattr(range_spec, "from_value", None)
            high = getattr(range_spec, "to_value", None)
            step = getattr(range_spec, "step", 0)
            if low is not None and value < low:
                return SetParametersResult(False, f"Parameter '{name}' is below minimum {low}")
            if high is not None and value > high:
                return SetParametersResult(False, f"Parameter '{name}' is above maximum {high}")
            if step:
                base = low or 0
                offset = (value - base) / step
                if abs(offset - round(offset)) > 1e-9:
                    return SetParametersResult(False, f"Parameter '{name}' does not satisfy step {step}")
        return SetParametersResult(True, "")

    @property
    def default_callback_group(self):
        if self._default_callback_group is None:
            from .callback_groups import MutuallyExclusiveCallbackGroup
            self._default_callback_group = MutuallyExclusiveCallbackGroup()
            self._callback_groups.append(self._default_callback_group)
        return self._default_callback_group

    @property
    def callback_groups(self):
        return list(self._callback_groups)

    def create_callback_group(self, group_type=None):
        if group_type is None:
            from .callback_groups import MutuallyExclusiveCallbackGroup
            group_type = MutuallyExclusiveCallbackGroup
        group = group_type()
        if group not in self._callback_groups:
            self._callback_groups.append(group)
        return group

    def _resolve_callback_group(self, callback_group):
        group = callback_group if callback_group is not None else self.default_callback_group
        if group not in self._callback_groups:
            self._callback_groups.append(group)
        return group

    def _register_entity_callback_group(self, entity, callback_group):
        if callback_group is None:
            return
        self._entity_callback_groups[entity] = callback_group
        add_entity = getattr(callback_group, "add_entity", None)
        if callable(add_entity):
            add_entity(entity)

    def _get_callback_group(self, entity):
        return self._entity_callback_groups.get(entity)

    def _unregister_entity_callback_group(self, entity):
        group = self._entity_callback_groups.pop(entity, None)
        if group is not None:
            remove_entity = getattr(group, "remove_entity", None)
            if callable(remove_entity):
                remove_entity(entity)

    def _begin_callback_execution(self, entity):
        group = self._get_callback_group(entity) if entity is not None else None
        if group is None:
            return None
        can_execute = getattr(group, "can_execute", None)
        if callable(can_execute) and not can_execute(entity):
            return None
        beginning_execution = getattr(group, "beginning_execution", None)
        if callable(beginning_execution) and not beginning_execution(entity):
            return None
        return group

    def _end_callback_execution(self, entity, group):
        if entity is None or group is None:
            return
        ending_execution = getattr(group, "ending_execution", None)
        if callable(ending_execution):
            ending_execution(entity)

    def _make_deferred_entity_enqueue(self):
        state = {"entity": None, "pending": []}
        lock = threading.Lock()

        def enqueue(cb, msg):
            with lock:
                entity = state["entity"]
                if entity is None:
                    state["pending"].append((cb, msg))
                    return
            self._enqueue_callback(cb, msg, entity)

        def bind(entity):
            with lock:
                state["entity"] = entity
                pending = state["pending"]
                state["pending"] = []
            for cb, msg in pending:
                self._enqueue_callback(cb, msg, entity)

        return enqueue, bind

    def _enqueue_callback_for_callback_owner(self, owner_callback, cb, msg):
        self._enqueue_callback(cb, msg, getattr(owner_callback, "__self__", None))

    # ------------------- Publisher / Subscription 等 -------------------
    def create_publisher(
        self,
        msg_type,
        topic: str,
        qos_profile: QoSProfile | int = 10,
        *,
        callback_group=None,
        event_callbacks=None,
        qos_overriding_options=None,
    ):
        self._raise_if_destroyed()
        del callback_group
        qos = qos_profile if isinstance(qos_profile, QoSProfile) else QoSProfile(depth=int(qos_profile))
        # 型解決（モジュール or クラスの両対応）
        _mod, msg_cls, _pubsub_cls = resolve_generated_type(msg_type)
        _patch_message_type_for_compat(msg_cls)
        key = self._cache_key(msg_cls)
        type_name = self._type_cache.get(key)
        if not type_name:
            ts = RegisteredType(msg_cls)
            type_name = ts.register(self._participant)
            self._type_cache[key] = type_name
        resolved_topic = self._resolve_topic_name(
            topic, avoid_ros_namespace_conventions=qos.avoid_ros_namespace_conventions
        )
        topic_obj, _ = self._create_topic(resolved_topic, type_name)
        pub = Publisher(
            self._participant,
            topic_obj,
            qos,
            msg_ctor=msg_cls,
            msg_module=_mod,
            pubsub_cls=_pubsub_cls,
            event_callbacks=event_callbacks,
            qos_overriding_options=qos_overriding_options,
        )
        with self._metadata_lock:
            if not vars(msg_cls).get("__lwrclpy_scalar_only__", False):
                self._configure_cuda_ipc_publisher(pub, resolved_topic, qos)
                self._configure_shared_memory_publisher(pub, resolved_topic, qos)
            self._track_entity(self._publishers, pub)
        return pub

    def create_subscription(
        self,
        msg_type,
        topic: str,
        callback,
        qos_profile: QoSProfile | int = 10,
        *,
        callback_group=None,
        raw: bool = False,
        event_callbacks=None,
        qos_overriding_options=None,
        content_filter_options=None,
        fast_callback: bool = False,
        expose_fields: Optional[bool] = None,
        batch_callback: bool = False,
        batch_size: Optional[int] = None,
    ):
        self._raise_if_destroyed()
        if raw:
            raise NotImplementedError(
                "create_subscription(raw=True) is not supported: rclpy raw "
                "subscriptions deliver serialized bytes, and lwrclpy does not "
                "currently expose an equivalent serialized receive path"
            )
        if expose_fields is None:
            expose_fields = not fast_callback
        group = self._resolve_callback_group(callback_group)
        qos = qos_profile if isinstance(qos_profile, QoSProfile) else QoSProfile(depth=int(qos_profile))
        # 型解決（モジュール or クラスの両対応）
        _mod, msg_cls, _pubsub_cls = resolve_generated_type(msg_type)
        _patch_message_type_for_compat(msg_cls)
        key = self._cache_key(msg_cls)
        type_name = self._type_cache.get(key)
        if not type_name:
            ts = RegisteredType(msg_cls)
            type_name = ts.register(self._participant)
            self._type_cache[key] = type_name
        resolved_topic = self._resolve_topic_name(
            topic, avoid_ros_namespace_conventions=qos.avoid_ros_namespace_conventions
        )
        topic_obj, _ = self._create_topic(resolved_topic, type_name)
        # メッセージ生成
        msg_ctor = msg_cls
        enqueue_subscription_callback, bind_subscription_callback = self._make_deferred_entity_enqueue()

        sub = Subscription(
            self._participant,
            topic_obj,
            qos,
            callback,
            msg_ctor,
            enqueue_subscription_callback,
            raw=raw,
            event_callbacks=event_callbacks,
            pubsub_cls=_pubsub_cls,
            msg_module=_mod,
            expose_fields=expose_fields,
            batch_callback=batch_callback,
            batch_size=batch_size,
            qos_overriding_options=qos_overriding_options,
            content_filter_options=content_filter_options,
        )
        self._register_entity_callback_group(sub, group)
        with self._metadata_lock:
            if not vars(msg_cls).get("__lwrclpy_scalar_only__", False):
                self._configure_cuda_ipc_subscription(sub, resolved_topic, qos)
                self._configure_shared_memory_subscription(sub, resolved_topic, qos)
            self._track_entity(self._subscriptions, sub)
        bind_subscription_callback(sub)
        return sub

    def create_client(self, srv_type, srv_name: str, qos_profile: QoSProfile | int = 10, *, callback_group=None):
        self._raise_if_destroyed()
        group = self._resolve_callback_group(callback_group)
        qos = qos_profile if isinstance(qos_profile, QoSProfile) else QoSProfile(depth=int(qos_profile))
        resolved = resolve_name(srv_name, self._namespace, self._name)
        enqueue_client_callback, bind_client_callback = self._make_deferred_entity_enqueue()

        client = Client(srv_type, resolved, qos, topic_prefix=self._service_prefix, enqueue_cb=enqueue_client_callback, context=self.context)
        client.callback_group = group
        self._track_entity(self._clients, client)
        self._register_entity_callback_group(client, group)
        bind_client_callback(client)
        return client

    def create_service(self, srv_type, srv_name: str, callback, qos_profile: QoSProfile | int = 10, *, callback_group=None):
        self._raise_if_destroyed()
        group = self._resolve_callback_group(callback_group)
        qos = qos_profile if isinstance(qos_profile, QoSProfile) else QoSProfile(depth=int(qos_profile))
        resolved = resolve_name(srv_name, self._namespace, self._name)
        enqueue_service_callback, bind_service_callback = self._make_deferred_entity_enqueue()

        service = Service(srv_type, resolved, callback, qos, topic_prefix=self._service_prefix, enqueue_cb=enqueue_service_callback, context=self.context)
        service.callback_group = group
        self._track_entity(self._services, service)
        self._register_entity_callback_group(service, group)
        bind_service_callback(service)
        return service

    def create_action_server(self, action_type, action_name: str, execute_callback, **kwargs):
        self._raise_if_destroyed()
        from .action import ActionServer
        server = ActionServer(self, action_type, action_name, execute_callback, **kwargs)
        self._track_entity(self._action_servers, server)
        return server

    def create_action_client(self, action_type, action_name: str, **kwargs):
        self._raise_if_destroyed()
        from .action import ActionClient
        client = ActionClient(self, action_type, action_name, **kwargs)
        self._track_entity(self._action_clients, client)
        return client

    def create_timer(
        self, timer_period_sec: float | None = None, callback=None, *, callback_group=None,
        oneshot: bool = False, autostart: bool = True, period_sec: float | None = None,
        clock: Clock | None = None,
    ):
        self._raise_if_destroyed()
        # Accept the original lwrclpy period_sec keyword as an alias.
        if period_sec is not None:
            if timer_period_sec is not None:
                raise TypeError("Specify only one of timer_period_sec and period_sec")
            timer_period_sec = period_sec
        if timer_period_sec is None or not callable(callback):
            raise TypeError("create_timer requires a period and a callable callback")
        from .timer import create_timer
        group = self._resolve_callback_group(callback_group)
        enqueue_timer_callback, bind_timer_callback = self._make_deferred_entity_enqueue()

        # Enqueue timer callbacks into the node's callback queue
        t = create_timer(timer_period_sec, callback, oneshot=oneshot,
                         enqueue_cb=enqueue_timer_callback, autostart=autostart,
                         clock=self.get_clock() if clock is None else clock)
        t.callback_group = group
        self._track_entity(self._timers, t)
        self._register_entity_callback_group(t, group)
        bind_timer_callback(t)
        return t

    def create_wall_timer(self, period_sec: float, callback):
        return self.create_timer(period_sec, callback, clock=Clock(clock_type=ClockType.STEADY_TIME))

    def create_guard_condition(self, callback, *, callback_group=None):
        self._raise_if_destroyed()
        group = self._resolve_callback_group(callback_group)
        enqueue_guard_callback, bind_guard_callback = self._make_deferred_entity_enqueue()

        gc = GuardCondition(callback, enqueue_guard_callback)
        self._track_entity(self._guard_conditions, gc)
        self._register_entity_callback_group(gc, group)
        bind_guard_callback(gc)
        return gc

    def _destroy_entity(self, collection, entity) -> bool:
        with self._callback_lock:
            if self._destroyed or entity not in collection:
                return False
            collection.remove(entity)
            pending = [item for item in self._callback_queue
                       if len(item) == 3 and item[2] is entity]
            if pending:
                self._callback_queue = deque(item for item in self._callback_queue
                                             if len(item) != 3 or item[2] is not entity)
        for callback, _, _ in pending:
            self._notify_dropped_callback(callback)
        self._unregister_entity_callback_group(entity)
        entity.destroy()
        return True

    def destroy_publisher(self, pub):
        with self._metadata_lock:
            if not self._destroy_entity(self._publishers, pub):
                return False
            # Publishers on a common topic share a metadata writer.
            for cache, attr, topic in (
                (self._cuda_ipc_metadata_publishers, "_cuda_ipc_metadata_pub", pub._cuda_ipc_topic_name),
                (self._shm_metadata_publishers, "_shm_metadata_pub", pub._shm_topic_name),
            ):
                writer = cache.get(topic)
                if writer is not None and not any(getattr(p, attr) is writer for p in self._publishers):
                    del cache[topic]
                    self._destroy_entity(self._publishers, writer)
            return True

    def destroy_subscription(self, sub):
        with self._metadata_lock:
            if not self._destroy_entity(self._subscriptions, sub):
                return False
            for reader in self._metadata_subscriptions.pop(sub, ()):
                self._destroy_entity(self._subscriptions, reader)
            return True

    def destroy_timer(self, timer):
        return self._destroy_entity(self._timers, timer)

    def destroy_client(self, client):
        return self._destroy_entity(self._clients, client)

    def destroy_service(self, service):
        return self._destroy_entity(self._services, service)

    def destroy_action_server(self, server):
        return self._destroy_entity(self._action_servers, server)

    def destroy_action_client(self, client):
        return self._destroy_entity(self._action_clients, client)

    def destroy_guard_condition(self, gc):
        return self._destroy_entity(self._guard_conditions, gc)

    def get_name(self):
        return self._name

    # ------------------- Graph introspection -------------------
    def _dds_topic_from_query(self, topic_name: str, no_mangle: bool = False) -> str:
        return topic_name if no_mangle else self._resolve_topic_name(topic_name)

    def _ros_topic_name_from_dds(self, topic_name: str) -> str:
        name = str(topic_name or "")
        if name.startswith(self._pubsub_prefix):
            name = name[len(self._pubsub_prefix):]
        if not name.startswith("/"):
            name = "/" + name
        return name

    def _entity_topic_name(self, entity, *, no_demangle: bool = False) -> str:
        getter = getattr(entity, "get_topic_name", None)
        if callable(getter):
            name = getter()
        else:
            topic = getattr(entity, "_topic", None)
            try:
                name = topic.get_name()
            except Exception:
                name = getattr(topic, "m_topicName", "")
        return str(name) if no_demangle else self._ros_topic_name_from_dds(str(name))

    def _type_name_from_class(self, cls) -> str:
        module = getattr(cls, "__module__", "")
        name = getattr(cls, "__name__", "")
        parts = module.split(".") if module else []
        if len(parts) >= 2 and parts[-1] in {"msg", "srv", "action"}:
            return f"{parts[-2]}/{parts[-1]}/{name}"
        if len(parts) >= 3 and parts[-2] in {"msg", "srv", "action"}:
            return f"{parts[-3]}/{parts[-2]}/{name}"
        return f"{module}.{name}" if module and name else name

    def _entity_topic_type(self, entity) -> str:
        msg_cls = getattr(entity, "_msg_ctor", None)
        if msg_cls is not None:
            return self._type_name_from_class(msg_cls)
        return ""

    def _service_type_name(self, entity) -> str:
        srv_type = getattr(entity, "_service_type", None)
        if srv_type is not None:
            return self._type_name_from_class(srv_type)
        req_cls = getattr(entity, "_request_cls", None)
        if req_cls is not None:
            module = getattr(req_cls, "__module__", "")
            package = module.split(".")[0] if module else ""
            service = getattr(req_cls, "__qualname__", "").split(".")[0] or getattr(req_cls, "__name__", "")
            if package and service:
                return f"{package}/srv/{service}"
        return ""

    def _endpoint_gid(self, entity) -> list[int]:
        native = getattr(entity, "_writer", None) or getattr(entity, "_reader", None)
        for attr in ("guid", "get_guid", "guid_prefix"):
            try:
                value = getattr(native, attr)
            except Exception:
                continue
            try:
                value = value()
            except TypeError:
                pass
            except Exception:
                continue
            data = self._bytes_from_endpoint_value(value)
            if data:
                return data[:16] + [0] * max(0, 16 - len(data))
        return [0] * 16

    @staticmethod
    def _bytes_from_endpoint_value(value) -> list[int]:
        if value is None:
            return []
        if isinstance(value, (bytes, bytearray, memoryview)):
            return [int(b) & 0xFF for b in bytes(value)]
        data = []
        try:
            iterator = iter(value)
        except TypeError:
            return []
        for item in iterator:
            try:
                data.append(int(item) & 0xFF)
            except Exception:
                return []
        return data

    def _endpoint_info(self, entity, endpoint_type: TopicEndpointTypeEnum) -> TopicEndpointInfo:
        return TopicEndpointInfo(
            node_name=self._name,
            node_namespace=self.get_namespace(),
            topic_type=self._entity_topic_type(entity),
            endpoint_type=endpoint_type,
            endpoint_gid=self._endpoint_gid(entity),
            qos_profile=getattr(entity, "_qos_profile", None),
        )

    def _matching_entities_for_topic(self, entities, topic_name: str, *, no_mangle: bool = False):
        expected = self._dds_topic_from_query(topic_name, no_mangle=no_mangle)
        return [
            entity
            for entity in list(entities)
            if self._entity_topic_name(entity, no_demangle=True) == expected
        ]

    def get_publishers_info_by_topic(self, topic_name: str, no_mangle: bool = False) -> List[TopicEndpointInfo]:
        self._raise_if_destroyed()
        return [
            self._endpoint_info(pub, TopicEndpointTypeEnum.PUBLISHER)
            for pub in self._matching_entities_for_topic(self._publishers, topic_name, no_mangle=no_mangle)
        ]

    def get_subscriptions_info_by_topic(self, topic_name: str, no_mangle: bool = False) -> List[TopicEndpointInfo]:
        self._raise_if_destroyed()
        return [
            self._endpoint_info(sub, TopicEndpointTypeEnum.SUBSCRIPTION)
            for sub in self._matching_entities_for_topic(self._subscriptions, topic_name, no_mangle=no_mangle)
        ]

    def count_publishers(self, topic_name: str) -> int:
        self._raise_if_destroyed()
        return len(self._matching_entities_for_topic(self._publishers, topic_name))

    def count_subscribers(self, topic_name: str) -> int:
        self._raise_if_destroyed()
        return len(self._matching_entities_for_topic(self._subscriptions, topic_name))

    def _names_and_types(self, entities, *, no_demangle: bool = False):
        topics: dict[str, set[str]] = {}
        for entity in list(entities):
            name = self._entity_topic_name(entity, no_demangle=no_demangle)
            topic_type = self._entity_topic_type(entity)
            topics.setdefault(name, set()).add(topic_type)
        return [(name, sorted(types)) for name, types in sorted(topics.items())]

    def get_topic_names_and_types(self, no_demangle: bool = False):
        self._raise_if_destroyed()
        topics: dict[str, set[str]] = {}
        for name, types in self._names_and_types(self._publishers + self._subscriptions, no_demangle=no_demangle):
            topics.setdefault(name, set()).update(types)
        return [(name, sorted(types)) for name, types in sorted(topics.items())]

    def _node_matches(self, node_name: str, node_namespace: str) -> bool:
        namespace = node_namespace or "/"
        if not namespace.startswith("/"):
            namespace = "/" + namespace
        return node_name == self._name and namespace.rstrip("/") == self.get_namespace().rstrip("/")

    def get_publisher_names_and_types_by_node(self, node_name: str, node_namespace: str, no_demangle: bool = False):
        self._raise_if_destroyed()
        if not self._node_matches(node_name, node_namespace):
            return []
        return self._names_and_types(self._publishers, no_demangle=no_demangle)

    def get_subscriber_names_and_types_by_node(self, node_name: str, node_namespace: str, no_demangle: bool = False):
        self._raise_if_destroyed()
        if not self._node_matches(node_name, node_namespace):
            return []
        return self._names_and_types(self._subscriptions, no_demangle=no_demangle)

    def get_node_names(self) -> List[str]:
        self._raise_if_destroyed()
        return [self._name]

    def get_node_names_and_namespaces(self) -> List[tuple[str, str]]:
        self._raise_if_destroyed()
        return [(self._name, self.get_namespace())]

    def get_node_names_and_namespaces_with_enclaves(self) -> List[tuple[str, str, str]]:
        self._raise_if_destroyed()
        return [(self._name, self.get_namespace(), "")]

    def _service_names_and_types(self, entities):
        services: dict[str, set[str]] = {}
        for entity in list(entities):
            services.setdefault(getattr(entity, "_service_name", ""), set()).add(self._service_type_name(entity))
        return [(name, sorted(types)) for name, types in sorted(services.items()) if name]

    def get_service_names_and_types(self):
        self._raise_if_destroyed()
        return self._service_names_and_types(self._services)

    def get_service_names_and_types_by_node(self, node_name: str, node_namespace: str):
        self._raise_if_destroyed()
        if not self._node_matches(node_name, node_namespace):
            return []
        return self._service_names_and_types(self._services)

    def get_client_names_and_types_by_node(self, node_name: str, node_namespace: str):
        self._raise_if_destroyed()
        if not self._node_matches(node_name, node_namespace):
            return []
        return self._service_names_and_types(self._clients)

    def destroy_node(self):
        with self._metadata_lock, self._callback_lock:
            if self._destroyed:
                return
            self._destroyed = True
            self._metadata_subscriptions.clear()
            self._cuda_ipc_metadata_publishers.clear()
            self._shm_metadata_publishers.clear()

        # Cancel timers first
        for t in self._timers:
            try:
                self._unregister_entity_callback_group(t)
                t.destroy()
            except Exception:
                pass
        self._timers.clear()

        # Stop guard-condition callbacks before DDS entities are torn down.
        for gc in self._guard_conditions:
            try:
                self._unregister_entity_callback_group(gc)
                gc.destroy()
            except Exception:
                pass
        self._guard_conditions.clear()

        # Drop queued callbacks before destroying DDS entities.  Dropped
        # callbacks release pending timer flags and reader loans; doing this at
        # the end can leave readers/writers in use while Fast DDS deletes them.
        with self._callback_lock:
            pending_callbacks = list(self._callback_queue)
            self._callback_queue.clear()
        for item in pending_callbacks:
            self._notify_dropped_callback(item[0])

        # Destroy clients
        for client in self._clients:
            try:
                self._unregister_entity_callback_group(client)
                client.destroy()
            except Exception:
                pass
        self._clients.clear()
        
        # Destroy services
        for service in self._services:
            try:
                self._unregister_entity_callback_group(service)
                service.destroy()
            except Exception:
                pass
        self._services.clear()

        # Destroy actions
        for server in self._action_servers:
            try:
                server.destroy()
            except Exception:
                pass
        self._action_servers.clear()
        for client in self._action_clients:
            try:
                client.destroy()
            except Exception:
                pass
        self._action_clients.clear()
        
        # Destroy subscriptions before publishers so local readers release any
        # matched writer state before Fast DDS deletes DataWriters.
        for sub in self._subscriptions:
            try:
                self._unregister_entity_callback_group(sub)
                sub.destroy()
            except Exception:
                pass
        self._subscriptions.clear()
        
        # Destroy publishers
        for pub in self._publishers:
            try:
                pub.destroy()
            except Exception:
                pass
        self._publishers.clear()

        self._entity_callback_groups.clear()

        self.context.untrack_node(self)

    def _resolve_std_msgs_string(self):
        try:
            from std_msgs.msg import String
        except Exception:
            return None
        try:
            mod, msg_cls, pubsub_cls = resolve_generated_type(String)
        except Exception:
            return None
        return mod, msg_cls, pubsub_cls

    def _ensure_registered_type(self, msg_cls) -> str | None:
        key = self._cache_key(msg_cls)
        type_name = self._type_cache.get(key)
        if type_name:
            return type_name
        try:
            ts = RegisteredType(msg_cls)
            type_name = ts.register(self._participant)
        except Exception:
            return None
        self._type_cache[key] = type_name
        return type_name

    def _create_cuda_ipc_metadata_publisher(self, source_topic: str, qos: QoSProfile) -> Publisher | None:
        try:
            from .cuda_ipc import cuda_metadata_topic
            metadata_topic = cuda_metadata_topic(source_topic)
        except Exception:
            return None
        cached = self._cuda_ipc_metadata_publishers.get(metadata_topic)
        if cached is not None:
            return cached
        resolved = self._resolve_std_msgs_string()
        if resolved is None:
            return None
        mod, msg_cls, pubsub_cls = resolved
        type_name = self._ensure_registered_type(msg_cls)
        if not type_name:
            return None
        topic_obj, _ = self._create_topic(metadata_topic, type_name)
        try:
            pub = Publisher(self._participant, topic_obj, qos, msg_ctor=msg_cls, msg_module=mod, pubsub_cls=pubsub_cls)
        except Exception:
            return None
        self._cuda_ipc_metadata_publishers[metadata_topic] = pub
        self._track_entity(self._publishers, pub)
        return pub

    def _create_cuda_ipc_metadata_subscription(self, source_topic: str, qos: QoSProfile, callback) -> Subscription | None:
        try:
            from .cuda_ipc import cuda_metadata_topic, get_string_data
            metadata_topic = cuda_metadata_topic(source_topic)
        except Exception:
            return None
        resolved = self._resolve_std_msgs_string()
        if resolved is None:
            return None
        mod, msg_cls, pubsub_cls = resolved
        type_name = self._ensure_registered_type(msg_cls)
        if not type_name:
            return None
        topic_obj, _ = self._create_topic(metadata_topic, type_name)

        def on_metadata(msg):
            callback(get_string_data(msg))

        def enqueue_metadata_callback(cb, msg):
            self._enqueue_callback_for_callback_owner(callback, cb, msg)

        try:
            sub = Subscription(
                self._participant,
                topic_obj,
                qos,
                on_metadata,
                msg_cls,
                enqueue_metadata_callback,
                raw=False,
                pubsub_cls=pubsub_cls,
                msg_module=mod,
            )
        except Exception:
            return None
        self._track_entity(self._subscriptions, sub)
        self._metadata_subscriptions.setdefault(callback.__self__, []).append(sub)
        return sub

    def _create_shared_memory_metadata_publisher(self, source_topic: str, qos: QoSProfile) -> Publisher | None:
        try:
            from .shared_memory import shared_memory_metadata_topic
            metadata_topic = shared_memory_metadata_topic(source_topic)
        except Exception:
            return None
        cached = self._shm_metadata_publishers.get(metadata_topic)
        if cached is not None:
            return cached
        resolved = self._resolve_std_msgs_string()
        if resolved is None:
            return None
        mod, msg_cls, pubsub_cls = resolved
        type_name = self._ensure_registered_type(msg_cls)
        if not type_name:
            return None
        topic_obj, _ = self._create_topic(metadata_topic, type_name)
        try:
            pub = Publisher(self._participant, topic_obj, qos, msg_ctor=msg_cls, msg_module=mod, pubsub_cls=pubsub_cls)
        except Exception:
            return None
        self._shm_metadata_publishers[metadata_topic] = pub
        self._track_entity(self._publishers, pub)
        return pub

    def _create_shared_memory_metadata_subscription(self, source_topic: str, qos: QoSProfile, callback) -> Subscription | None:
        try:
            from .shared_memory import shared_memory_metadata_topic, get_string_data
            metadata_topic = shared_memory_metadata_topic(source_topic)
        except Exception:
            return None
        resolved = self._resolve_std_msgs_string()
        if resolved is None:
            return None
        mod, msg_cls, pubsub_cls = resolved
        type_name = self._ensure_registered_type(msg_cls)
        if not type_name:
            return None
        topic_obj, _ = self._create_topic(metadata_topic, type_name)

        def on_metadata(msg):
            callback(get_string_data(msg))

        def enqueue_metadata_callback(cb, msg):
            self._enqueue_callback_for_callback_owner(callback, cb, msg)

        try:
            sub = Subscription(
                self._participant,
                topic_obj,
                qos,
                on_metadata,
                msg_cls,
                enqueue_metadata_callback,
                raw=False,
                pubsub_cls=pubsub_cls,
                msg_module=mod,
            )
        except Exception:
            return None
        self._track_entity(self._subscriptions, sub)
        self._metadata_subscriptions.setdefault(callback.__self__, []).append(sub)
        return sub

    def _configure_cuda_ipc_publisher(self, pub: Publisher, resolved_topic: str, qos: QoSProfile) -> None:
        try:
            from .cuda_ipc import cuda_metadata_topic
            metadata_pub = self._create_cuda_ipc_metadata_publisher(resolved_topic, qos)
            if metadata_pub is not None:
                pub._set_cuda_ipc_metadata_publisher(metadata_pub, cuda_metadata_topic(resolved_topic))
        except Exception:
            pass

    def _configure_cuda_ipc_subscription(self, sub: Subscription, resolved_topic: str, qos: QoSProfile) -> None:
        try:
            from .cuda_ipc import cuda_metadata_topic
            metadata_topic = cuda_metadata_topic(resolved_topic)
            sub._set_cuda_ipc_topic(metadata_topic)
            self._create_cuda_ipc_metadata_subscription(resolved_topic, qos, sub._update_cuda_ipc_metadata)
        except Exception:
            pass

    def _configure_shared_memory_publisher(self, pub: Publisher, resolved_topic: str, qos: QoSProfile) -> None:
        try:
            from .shared_memory import shared_memory_metadata_topic
            metadata_pub = self._create_shared_memory_metadata_publisher(resolved_topic, qos)
            if metadata_pub is not None:
                pub._set_shared_memory_metadata_publisher(
                    metadata_pub, shared_memory_metadata_topic(resolved_topic),
                    domain_id=self.context.get_domain_id(),
                )
        except Exception:
            pass

    def _configure_shared_memory_subscription(self, sub: Subscription, resolved_topic: str, qos: QoSProfile) -> None:
        try:
            from .shared_memory import shared_memory_metadata_topic
            metadata_topic = shared_memory_metadata_topic(resolved_topic)
            sub._set_shared_memory_topic(metadata_topic, domain_id=self.context.get_domain_id())
            self._create_shared_memory_metadata_subscription(resolved_topic, qos, sub._update_shared_memory_metadata)
        except Exception:
            pass

    # ------------- internal helpers -----------------
    def _create_topic(self, name: str, type_name: str):
        # The shared cache also checks that the requested DDS type matches.
        return get_or_create_topic(self._participant, name, type_name)

    # ---- executor enqueue/dequeue -------------------------------------------------
    @staticmethod
    def _notify_dropped_callback(cb) -> None:
        """Tell a dropped callback's owner so pending flags/loans are released.

        Producers (timers, guard conditions, subscription drains, loan-holding
        callbacks) attach a ``_lwrclpy_on_dropped`` attribute; without this
        notification a bounded queue overflow would leave their one-pending
        guard set forever or leak DDS reader loans.
        """
        hook = getattr(cb, "_lwrclpy_on_dropped", None)
        if callable(hook):
            try:
                hook()
            except Exception:
                pass

    def _enqueue_callback(self, cb, msg, entity=None):
        dropped_new = False
        dropped_item = None
        with self._callback_lock:
            if self._destroyed:
                dropped_new = True
            elif self._callback_queue_maxsize and len(self._callback_queue) >= self._callback_queue_maxsize:
                if self._callback_queue_drop_policy == "drop_newest":
                    self._callback_drop_count += 1
                    dropped_new = True
                else:
                    dropped_item = self._callback_queue.popleft()
                    self._callback_drop_count += 1
            if not dropped_new:
                self._callback_queue.append((cb, msg, entity))
        if dropped_item is not None:
            self._notify_dropped_callback(dropped_item[0])
        if dropped_new:
            self._notify_dropped_callback(cb)
            return
        # Wake the executor immediately after enqueuing
        wake = self._executor_wake_event
        if wake is not None:
            wake.set()

    def _drain_callbacks(self):
        queue = []
        while True:
            item = self._pop_callback()
            if item is None:
                break
            queue.append(item)
        return queue

    def _pop_callback(self):
        with self._callback_lock:
            remaining = len(self._callback_queue)
        skipped = []
        result = None
        for _ in range(remaining):
            with self._callback_lock:
                try:
                    item = self._callback_queue.popleft()
                except IndexError:
                    break
            if len(item) == 3:
                cb, msg, entity = item
            else:
                cb, msg = item
                entity = None
            group = self._begin_callback_execution(entity)
            if entity is not None and self._get_callback_group(entity) is not None and group is None:
                # Keep skipped items aside and restore them to the FRONT of
                # the queue below; re-appending to the back would let a later
                # callback of the same busy group overtake this one.
                skipped.append(item)
                continue
            result = (cb, msg, entity, group)
            break
        if skipped:
            with self._callback_lock:
                self._callback_queue.extendleft(reversed(skipped))
        return result

    def _has_pending_work(self) -> bool:
        """Internal: check if callbacks are queued or timers are still active."""
        with self._callback_lock:
            if self._callback_queue:
                return True
        for t in self._timers:
            try:
                if not t.is_canceled():
                    return True
            except Exception:
                continue
        return False

    @property
    def performance_stats(self) -> dict[str, object]:
        with self._callback_lock:
            queue_size = len(self._callback_queue)
            dropped = self._callback_drop_count
        return {
            "callback_queue_size": queue_size,
            "callback_queue_maxsize": self._callback_queue_maxsize,
            "callback_queue_drop_policy": self._callback_queue_drop_policy,
            "callback_drop_count": dropped,
        }


# --- Module-level helpers to mirror rclpy API --------------------------------
def create_node(name: Optional[str] = None, **kwargs) -> Node:
    return Node(name, **kwargs)


def create_rate(hz: float) -> _WallRate:
    return _WallRate(hz)


Rate = _WallRate
