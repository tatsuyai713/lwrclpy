import importlib
import os
import threading
import types


TOPIC_PREFIX = "rt/"
SERVICE_REQUEST_PREFIX = "rq/"
SERVICE_RESPONSE_PREFIX = "rr/"
ACTION_PREFIX = "ra/"

_RETCODE_OK_UNSET = object()
_retcode_ok_const = _RETCODE_OK_UNSET
_resolve_generated_type_cache = {}
_resolve_service_type_cache = {}
_resolve_action_type_cache = {}
_topic_cache = {}
_cache_lock = threading.RLock()


def env_int(name: str, default: int, *, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except Exception:
        return default


def clear_topic_cache(participant=None) -> None:
    """Drop cached Topic references.

    The cache stores Topic objects together with their participant so repeated
    publisher/subscription creation can reuse existing Fast DDS topics.  During
    shutdown those strong references must be released; otherwise the Python
    cache can keep the participant and its native background state alive after
    all nodes have been destroyed.
    """
    with _cache_lock:
        if participant is None:
            _topic_cache.clear()
            return
        participant_id = id(participant)
        for key, cached in list(_topic_cache.items()):
            cached_participant = cached[0] if cached else None
            if key[0] == participant_id or cached_participant is participant:
                _topic_cache.pop(key, None)


def set_fastdds_duration(duration, seconds: int, nanosec: int) -> None:
    """Set Fast DDS Duration_t fields across SWIG wrapper variants."""
    for name, value in (("seconds", int(seconds)), ("nanosec", int(nanosec))):
        current = getattr(duration, name, None)
        if callable(current):
            try:
                current(value)
                continue
            except TypeError:
                pass
        setattr(duration, name, value)


def metadata_topic_key(topic: str) -> str:
    """Avoid aliasing distinct DDS topics such as rt/a/b and rt/a_b."""
    # Keep the existing spelling for flat ROS names without trailing underscores.
    if topic.startswith(TOPIC_PREFIX):
        suffix = topic[len(TOPIC_PREFIX):]
        if (suffix and len(suffix) <= 128 and suffix.isascii()
                and suffix.replace("_", "").isalnum() and not suffix.endswith("_")):
            return "rt_" + suffix
    # Bound the size of hidden DDS names and local filesystem components.
    from hashlib import sha256
    return "v2_" + sha256(topic.encode("utf-8")).hexdigest()


def service_topics(name: str, prefix: str = ""):
    cleaned = name.lstrip("/")
    req = f"{SERVICE_REQUEST_PREFIX}{cleaned}Request"
    res = f"{SERVICE_RESPONSE_PREFIX}{cleaned}Reply"
    if prefix:
        if not req.startswith(prefix):
            req = prefix + req
        if not res.startswith(prefix):
            res = prefix + res
    return req, res


def _get_retcode_ok_const():
    global _retcode_ok_const
    if _retcode_ok_const is _RETCODE_OK_UNSET:
        try:
            import fastdds  # type: ignore
            _retcode_ok_const = getattr(fastdds, "RETCODE_OK", 0)
        except Exception:
            _retcode_ok_const = 0
    return _retcode_ok_const


def _retcode_is_ok(rc, *, none_is_ok: bool = False) -> bool:
    """Return True if 'rc' represents RETCODE_OK across Fast DDS bindings."""
    if rc is None:
        return none_is_ok
    if isinstance(rc, bool):
        return rc
    ok_const = _get_retcode_ok_const()
    try:
        if rc == ok_const:
            return True
    except Exception:
        pass
    try:
        rc_int = int(rc)
    except Exception:
        return False
    try:
        ok_int = int(ok_const)
    except Exception:
        ok_int = 0
    return rc_int == ok_int


def _count_value(value) -> int | None:
    if callable(value):
        try:
            value = value()
        except Exception:
            return None
    try:
        return int(value)
    except Exception:
        return None


def _matched_status_count(method, status_factory=None) -> int | None:
    """Read a Fast DDS matched status count across return-value/output-param bindings."""
    try:
        status = method()
        if hasattr(status, "current_count"):
            return _count_value(getattr(status, "current_count"))
    except TypeError:
        pass
    except Exception:
        return None

    if status_factory is not None:
        try:
            status = status_factory()
            rc = method(status)
            if _retcode_is_ok(rc, none_is_ok=True) and hasattr(status, "current_count"):
                return _count_value(getattr(status, "current_count"))
        except Exception:
            return None
    return None


def _matched_handle_count(method, handles_factory=None) -> int | None:
    """Read a Fast DDS matched handle count across return-value/output-param bindings."""
    try:
        handles = method()
        if hasattr(handles, "__len__"):
            return _count_value(len(handles))
    except TypeError:
        pass
    except Exception:
        return None

    if handles_factory is not None:
        try:
            handles = handles_factory()
            rc = method(handles)
            if _retcode_is_ok(rc, none_is_ok=True) and hasattr(handles, "__len__"):
                return _count_value(len(handles))
        except Exception:
            return None
    return None


def _pubsub_type_supports_data_sharing(pubsub_cls) -> bool:
    """Return whether a generated PubSubType is known to support DataSharing."""
    if pubsub_cls is None:
        return False
    try:
        pubsub_type = pubsub_cls()
        is_bounded = getattr(pubsub_type, "is_bounded", None)
        if callable(is_bounded) and not bool(is_bounded()):
            return False
    except Exception:
        return True
    return True


def _pubsub_type_is_plain(pubsub_cls) -> bool:
    """Return whether a generated PubSubType is fixed-size/plain.

    Fast DDS generated Python bindings expose ``is_plain(data_representation)``
    for types whose serialized size is fixed.  Those are the types that can use
    middleware loaning without changing the rclpy-style callback API.
    """
    if pubsub_cls is None:
        return False
    try:
        pubsub_type = pubsub_cls()
    except Exception:
        return False

    is_plain = getattr(pubsub_type, "is_plain", None)
    if not callable(is_plain):
        return False

    try:
        return bool(is_plain())
    except TypeError:
        pass
    except Exception:
        return False

    for representation in (0, 1, 2, 3):
        try:
            if bool(is_plain(representation)):
                return True
        except Exception:
            continue
    return False


def _normalize_namespace(ns: str) -> str:
    """Normalize namespace per ROS 2 rules (leading slash, no trailing slash except root)."""
    if not ns:
        return ""
    ns = "/" + ns.lstrip("/")
    if len(ns) > 1 and ns.endswith("/"):
        ns = ns.rstrip("/")
    return ns


def _join_with_namespace(ns: str, name: str) -> str:
    ns = ns.rstrip("/")
    name = name.lstrip("/")
    if not ns:
        return "/" + name if name else "/"
    if not name:
        return ns
    return ns + "/" + name


def resolve_name(name: str, namespace: str, node_name: str) -> str:
    """
    Resolve ROS graph names (topics/services) following ROS 2 name resolution rules:
      - absolute: /foo stays /foo
      - relative: foo -> <namespace>/foo
      - private: ~foo -> <namespace>/<node_name>/foo
    Reference: https://design.ros2.org/articles/topic_and_service_names.html
    Returns an absolute name starting with "/".
    """
    if not name:
        return _normalize_namespace(namespace) or "/"
    if name.startswith("~"):
        ns = _normalize_namespace(namespace)
        base = _join_with_namespace(ns or "/", node_name)
        return _join_with_namespace(base, name[1:])
    if name.startswith("/"):
        cleaned = name.lstrip("/")
        return "/" + cleaned
    ns = _normalize_namespace(namespace)
    return _join_with_namespace(ns or "/", name)


def resolve_generated_type(obj):
    """
    fastddsgen -python 生成物を指す `obj` (モジュール or クラス) から
    (module, msg_cls, pubsub_cls) を返す。

    期待する命名:
      - モジュールに <Name> クラスと <Name>PubSubType が同居
      - もしくはクラスを直接渡す（この場合は pubsub 名は <ClassName>PubSubType）
    """
    cache_key = obj
    with _cache_lock:
        cached = _resolve_generated_type_cache.get(cache_key)
        if cached is not None:
            return cached

    # 1) 基底モジュールを取得
    if isinstance(obj, type):  # クラスが渡された
        msg_cls = obj
        mod = importlib.import_module(obj.__module__)
        pubsub_name = obj.__name__ + "PubSubType"
        pubsub_cls = getattr(mod, pubsub_name, None)
        if pubsub_cls is None:
            # 安全側：モジュール内を総当たり
            pubsub_cls = _find_first_pubsub(mod, prefer=obj.__name__)
        if pubsub_cls is None:
            raise RuntimeError(
                f"PubSubType not found (expected '{pubsub_name}') in module '{mod.__name__}'"
            )
        result = (mod, msg_cls, pubsub_cls)
        with _cache_lock:
            _resolve_generated_type_cache[cache_key] = result
        return result

    # モジュールが渡された場合
    if isinstance(obj, types.ModuleType):
        mod = obj
    else:
        # __init__.py の動的再エクスポートで来る可能性に備え、__module__ 経由で辿る
        mod = importlib.import_module(obj.__module__)

    # 2) モジュール内から候補抽出
    pubsub_cls, msg_cls = _pair_from_module(mod)
    if pubsub_cls is None or msg_cls is None:
        raise RuntimeError("Failed to resolve generated type (module/class mismatch)")
    result = (mod, msg_cls, pubsub_cls)
    with _cache_lock:
        _resolve_generated_type_cache[cache_key] = result
    return result


def resolve_service_type(obj):
    """
    推定ルール:
      - rclpy 互換: <Srv>.Request / <Srv>.Response を持つ
      - fastddsgen 出力: <Srv>_request / <Srv>_response などがモジュールに居る
    戻り値: (request_cls, response_cls, request_pubsub_cls, response_pubsub_cls)
    """
    with _cache_lock:
        cached = _resolve_service_type_cache.get(obj)
        if cached is not None:
            return cached

    mod = None
    # rclpy スタイルのクラス (Request/Response 属性)
    if isinstance(obj, type):
        mod = importlib.import_module(obj.__module__)
        req = getattr(obj, "Request", None)
        res = getattr(obj, "Response", None)
    else:
        mod = importlib.import_module(obj.__module__)
        req = getattr(obj, "Request", None)
        res = getattr(obj, "Response", None)
    # fastddsgen 名寄せ (Foo_Request / Foo_Response)
    if req is None:
        req = getattr(mod, f"{obj.__name__}Request", None) if isinstance(obj, type) else None
    if res is None:
        res = getattr(mod, f"{obj.__name__}Response", None) if isinstance(obj, type) else None

    # fallback: scan module for *Request/*Response
    if req is None or res is None:
        for name in dir(mod):
            if req is None and name.lower().endswith("request"):
                cand = getattr(mod, name)
                if isinstance(cand, type):
                    req = cand
            if res is None and name.lower().endswith("response"):
                cand = getattr(mod, name)
                if isinstance(cand, type):
                    res = cand
    if req is None or res is None:
        raise RuntimeError("Could not resolve service Request/Response classes")

    _mod, req_cls, req_pubsub = resolve_generated_type(req)
    _mod, res_cls, res_pubsub = resolve_generated_type(res)
    result = (req_cls, res_cls, req_pubsub, res_pubsub)
    with _cache_lock:
        _resolve_service_type_cache[obj] = result
    return result


def _get_cancel_goal_types():
    """
    Get CancelGoal Request/Response types from action_msgs.
    Handles both rclpy-style (CancelGoal.Request) and fastddsgen-style (CancelGoal_Request).
    """
    try:
        import action_msgs.srv.CancelGoal as cg_mod
        # Try rclpy-style first
        cancel_goal_srv = getattr(cg_mod, "CancelGoal", None)
        if cancel_goal_srv is not None:
            req = getattr(cancel_goal_srv, "Request", None)
            res = getattr(cancel_goal_srv, "Response", None)
            if req is not None and res is not None:
                return req, res
        # Try fastddsgen-style
        req = getattr(cg_mod, "CancelGoal_Request", None)
        res = getattr(cg_mod, "CancelGoal_Response", None)
        if req is not None and res is not None:
            return req, res
    except ImportError:
        pass
    return None, None


def resolve_action_type(action_type):
    """
    Resolve ROS2-style action generated classes.
    Supports both rclpy-style nested classes (Goal, Result, SendGoal.Request) and
    fastddsgen-style flat classes (<ActionName>_Goal, <ActionName>_SendGoal_Request).
    
    For rclpy-style:
      Expects attributes: Goal, Result, Feedback,
        SendGoal (with Request/Response),
        GetResult (with Request/Response),
        FeedbackMessage,
        CancelGoal (action_msgs/srv/CancelGoal)
    
    For fastddsgen-style:
      Expects attributes: <ActionName>_Goal, <ActionName>_Result, <ActionName>_Feedback,
        <ActionName>_SendGoal_Request, <ActionName>_SendGoal_Response,
        <ActionName>_GetResult_Request, <ActionName>_GetResult_Response,
        <ActionName>_FeedbackMessage
    """
    with _cache_lock:
        cached = _resolve_action_type_cache.get(action_type)
        if cached is not None:
            return cached

    # Determine action name from module or type
    action_name = None
    if isinstance(action_type, type):
        action_name = action_type.__name__
    elif hasattr(action_type, "__name__"):
        # Module: extract base name from module path
        mod_name = action_type.__name__
        action_name = mod_name.split(".")[-1] if mod_name else None
    
    # Try rclpy-style first
    goal_cls = getattr(action_type, "Goal", None)
    result_cls = getattr(action_type, "Result", None)
    feedback_cls = getattr(action_type, "Feedback", None)
    send_goal = getattr(action_type, "SendGoal", None)
    get_result = getattr(action_type, "GetResult", None)
    feedback_msg_cls = getattr(action_type, "FeedbackMessage", None)
    cancel_srv = getattr(action_type, "CancelGoal", None)

    # If rclpy-style is available
    if all([goal_cls, result_cls, feedback_cls, send_goal, get_result, feedback_msg_cls]):
        send_goal_req = getattr(send_goal, "Request", None)
        send_goal_res = getattr(send_goal, "Response", None)
        get_result_req = getattr(get_result, "Request", None)
        get_result_res = getattr(get_result, "Response", None)
        if all([send_goal_req, send_goal_res, get_result_req, get_result_res]):
            # Resolve CancelGoal
            cancel_req = None
            cancel_res = None
            if cancel_srv is not None:
                cancel_req = getattr(cancel_srv, "Request", None)
                cancel_res = getattr(cancel_srv, "Response", None)
            # If CancelGoal not found from action type, try action_msgs
            if cancel_req is None or cancel_res is None:
                cancel_req, cancel_res = _get_cancel_goal_types()
            if cancel_req is None or cancel_res is None:
                raise RuntimeError("CancelGoal Request/Response not found")
            result = {
                "goal": goal_cls,
                "result": result_cls,
                "feedback": feedback_cls,
                "send_goal_req": send_goal_req,
                "send_goal_res": send_goal_res,
                "get_result_req": get_result_req,
                "get_result_res": get_result_res,
                "feedback_msg": feedback_msg_cls,
                "cancel_req": cancel_req,
                "cancel_res": cancel_res,
            }
            with _cache_lock:
                _resolve_action_type_cache[action_type] = result
            return result
    
    # Try fastddsgen-style (flat class names)
    if action_name:
        goal_cls = getattr(action_type, f"{action_name}_Goal", None)
        result_cls = getattr(action_type, f"{action_name}_Result", None)
        feedback_cls = getattr(action_type, f"{action_name}_Feedback", None)
        feedback_msg_cls = getattr(action_type, f"{action_name}_FeedbackMessage", None)
        send_goal_req = getattr(action_type, f"{action_name}_SendGoal_Request", None)
        send_goal_res = getattr(action_type, f"{action_name}_SendGoal_Response", None)
        get_result_req = getattr(action_type, f"{action_name}_GetResult_Request", None)
        get_result_res = getattr(action_type, f"{action_name}_GetResult_Response", None)
        
        if all([goal_cls, result_cls, feedback_cls, feedback_msg_cls,
                send_goal_req, send_goal_res, get_result_req, get_result_res]):
            # Get CancelGoal from action_msgs
            cancel_req, cancel_res = _get_cancel_goal_types()
            if cancel_req is None or cancel_res is None:
                raise RuntimeError("CancelGoal Request/Response not found in action_msgs")
            result = {
                "goal": goal_cls,
                "result": result_cls,
                "feedback": feedback_cls,
                "send_goal_req": send_goal_req,
                "send_goal_res": send_goal_res,
                "get_result_req": get_result_req,
                "get_result_res": get_result_res,
                "feedback_msg": feedback_msg_cls,
                "cancel_req": cancel_req,
                "cancel_res": cancel_res,
            }
            with _cache_lock:
                _resolve_action_type_cache[action_type] = result
            return result
    
    raise RuntimeError(
        f"Action type missing required classes. "
        f"Expected rclpy-style (Goal/Result/Feedback/SendGoal/GetResult/FeedbackMessage) or "
        f"fastddsgen-style ({action_name}_Goal/{action_name}_Result/etc)"
    )


def _find_first_pubsub(mod, prefer: str | None = None):
    # <Name>PubSubType を優先
    if prefer:
        cand = prefer + "PubSubType"
        if hasattr(mod, cand):
            return getattr(mod, cand)
    # それ以外の *PubSubType でも可
    for n in dir(mod):
        if n.endswith("PubSubType"):
            return getattr(mod, n)
    return None


def _pair_from_module(mod):
    pubsub = _find_first_pubsub(mod)
    if pubsub is None:
        return None, None
    # たとえば StringPubSubType -> String を優先
    base = pubsub.__name__.removesuffix("PubSubType")
    msg_cls = getattr(mod, base, None)
    if isinstance(msg_cls, type):
        return pubsub, msg_cls
    # フォールバック：最初に見つかったクラス
    for n in dir(mod):
        obj = getattr(mod, n)
        if isinstance(obj, type) and not n.endswith("PubSubType"):
            return pubsub, obj
    return pubsub, None


def get_or_create_topic(participant, name: str, type_name: str):
    """
    Reuse an existing Topic on the participant when the name is already registered.
    Returns (topic, owned) where owned=False means an existing Topic was reused.
    """
    import fastdds  # local import to avoid mandatory dependency at import-time

    cache_key = (id(participant), name)
    # Hold the lock across find/create: two threads racing to create the same
    # topic would otherwise both miss the cache and the second create_topic
    # call would fail with a spurious RuntimeError.
    with _cache_lock:
        cached = _topic_cache.get(cache_key)
        if cached is not None and cached[0] is not participant:
            _topic_cache.pop(cache_key, None)
            cached = None
        if cached is not None:
            _cached_participant, topic_obj, cached_type = cached
            if cached_type and cached_type != type_name:
                raise RuntimeError(
                    f"Topic '{name}' already exists with type '{cached_type}' (requested '{type_name}')"
                )
            return topic_obj, False

        # Try to reuse an existing Topic instance first
        try:
            duration = fastdds.Duration_t()
            set_fastdds_duration(duration, 0, 0)
            existing_topic = participant.find_topic(name, duration)
        except Exception:
            existing_topic = None
        if existing_topic is not None:
            # Ensure type matches
            get_type_name = getattr(existing_topic, "get_type_name", None)
            if not callable(get_type_name):
                return existing_topic, False
            try:
                existing_type = get_type_name()
            except Exception as exc:
                raise RuntimeError(
                    f"Topic '{name}' already exists but its type could not be verified"
                ) from exc
            if existing_type and existing_type != type_name:
                raise RuntimeError(
                    f"Topic '{name}' already exists with type '{existing_type}' (requested '{type_name}')"
                )
            _topic_cache[cache_key] = (participant, existing_topic, existing_type)
            return existing_topic, False

        tq = fastdds.TopicQos()
        participant.get_default_topic_qos(tq)
        topic_obj = participant.create_topic(name, type_name, tq)
        if topic_obj is None:
            raise RuntimeError(f"Failed to create topic '{name}'")
        _topic_cache[cache_key] = (participant, topic_obj, type_name)
        return topic_obj, True
