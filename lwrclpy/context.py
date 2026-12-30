import asyncio
import threading
import os
import atexit
import weakref
import warnings
import logging
from typing import Optional, Any

try:
    import fastdds  # type: ignore
except Exception:
    fastdds = None

__all__ = ["init", "shutdown", "ok", "is_shutdown", "get_participant", "try_shutdown", "Context", "get_domain_id", "get_default_context"]

_lock = threading.RLock()
# Idle contexts need not be retained until process exit. Pin native owners
# separately until shutdown moves their participants to the retirement list.
_active_contexts = weakref.WeakSet()
_native_contexts = set()
_retired_participants = []
_atexit_registered = False
_logger = logging.getLogger(__name__)


def _parse_domain_id(value: Any, *, source: str = "domain_id") -> int:
    try:
        domain_id = int(value)
    except (TypeError, ValueError):
        warnings.warn(f"Ignoring invalid {source}={value!r}; using domain 0", RuntimeWarning, stacklevel=2)
        return 0
    if not 0 <= domain_id <= 232:
        warnings.warn(f"Ignoring out-of-range {source}={value!r}; using domain 0", RuntimeWarning, stacklevel=2)
        return 0
    return domain_id


def _domain_id_from_env() -> int:
    # Prefer the project-specific override, then ROS 2 compatibility.
    for name in ("LWRCL_DOMAIN_ID", "ROS_DOMAIN_ID"):
        value = os.environ.get(name)
        if value is not None:
            return _parse_domain_id(value, source=name)
    return 0


def _delete_participant(participant) -> None:
    if participant is None or fastdds is None:
        return
    try:
        delete_contained = getattr(participant, "delete_contained_entities", None)
        if callable(delete_contained):
            delete_contained()
    except Exception:
        _logger.debug("Fast DDS delete_contained_entities failed during shutdown", exc_info=True)
    try:
        factory = fastdds.DomainParticipantFactory.get_instance()
        delete_participant = getattr(factory, "delete_participant", None)
        if callable(delete_participant):
            delete_participant(participant)
    except Exception:
        _logger.debug("Fast DDS delete_participant failed during shutdown", exc_info=True)


def _atexit_shutdown():
    # Some Fast DDS bindings still have references to the participant after
    # shutdown. Keep the existing policy of final native deletion at exit.
    with _lock:
        contexts = list(_active_contexts)
    for context in contexts:
        context.try_shutdown()
    while _retired_participants:
        _delete_participant(_retired_participants.pop())


class Context:
    """An independent DDS domain and the lifetime of its nodes."""

    def __init__(self):
        self._lock = threading.RLock()
        self._initialized = False
        self._shutdown_flag = False
        self._participant = None
        self._domain_id = _domain_id_from_env()
        self._nodes = {}
        self._entities = {}
        self._callbacks = []

    def init(self, args=None, *, domain_id: Optional[int] = None):
        global _atexit_registered
        with self._lock:
            if self._initialized:
                if self._shutdown_flag:
                    raise RuntimeError("Context is shutting down")
                return
            if fastdds is None:
                raise RuntimeError("Fast DDS Python bindings not found")
            self._domain_id = _domain_id_from_env() if domain_id is None else _parse_domain_id(domain_id)
            with _lock:
                if not _atexit_registered:
                    atexit.register(_atexit_shutdown)
                    _atexit_registered = True
                _active_contexts.add(self)
            self._shutdown_flag = False
            self._initialized = True

    def get_participant(self):
        """Create DDS resources only when a communication endpoint needs them."""
        with self._lock:
            if not self.ok():
                raise RuntimeError("Context not initialized")
            if self._participant is None:
                factory = fastdds.DomainParticipantFactory.get_instance()
                qos = fastdds.DomainParticipantQos()
                factory.get_default_participant_qos(qos)
                self._participant = factory.create_participant(self._domain_id, qos)
                if self._participant is None:
                    raise RuntimeError("Failed to create DomainParticipant")
                with _lock:
                    _native_contexts.add(self)
            return self._participant

    def get_domain_id(self) -> int:
        return self._domain_id

    def ok(self) -> bool:
        return self._initialized and not self._shutdown_flag

    def _track(self, registry, item):
        with self._lock:
            if not self.ok():
                raise RuntimeError("Context not initialized")
            key = id(item)

            def remove(ref):
                with self._lock:
                    if registry.get(key) is ref:
                        registry.pop(key)

            registry[key] = weakref.ref(item, remove)

    def track_node(self, node):
        self._track(self._nodes, node)

    def untrack_node(self, node):
        with self._lock:
            self._nodes.pop(id(node), None)

    def track_entity(self, entity):
        self._track(self._entities, entity)

    def untrack_entity(self, entity):
        with self._lock:
            self._entities.pop(id(entity), None)

    def on_shutdown(self, callback):
        if not callable(callback):
            raise TypeError("Shutdown callback must be callable")
        with self._lock:
            if not self._shutdown_flag:
                self._callbacks.append(callback)
                return
        callback()

    def shutdown(self):
        self.try_shutdown()

    def try_shutdown(self) -> bool:
        with self._lock:
            if not self.ok():
                return False
            self._shutdown_flag = True
            nodes, self._nodes = self._nodes, {}
            entities, self._entities = self._entities, {}
            callbacks, self._callbacks = self._callbacks, []
            participant, self._participant = self._participant, None

        # Release the lock before running user callbacks or joining timers.
        try:
            for registry, method in ((nodes, "destroy_node"), (entities, "destroy")):
                for ref in reversed(list(registry.values())):
                    obj = ref()
                    if obj is not None:
                        try:
                            getattr(obj, method)()
                        except asyncio.CancelledError:
                            _logger.debug("Context cleanup cancelled in %s", method)
                        except Exception:
                            _logger.exception("Context cleanup failed in %s", method)
            for callback in callbacks:
                try:
                    callback()
                except asyncio.CancelledError:
                    _logger.debug("Shutdown callback cancelled")
                except Exception:
                    _logger.exception("Shutdown callback failed")
        finally:
            with self._lock, _lock:
                _active_contexts.discard(self)
                if participant is not None:
                    from .utils import clear_topic_cache
                    clear_topic_cache(participant)
                    _retired_participants.append(participant)
                    _native_contexts.discard(self)
                self._initialized = False
        return True


_default_context = Context()


def get_default_context() -> Context:
    return _default_context


def init(args=None, *, domain_id: Optional[int] = None):
    _default_context.init(args=args, domain_id=domain_id)


def shutdown(*, force_exit: bool = False):
    stopped = _default_context.try_shutdown()
    if stopped and force_exit:
        os._exit(0)


def try_shutdown():
    _default_context.try_shutdown()


def ok() -> bool:
    return _default_context.ok()


def is_shutdown() -> bool:
    return _default_context._shutdown_flag


def get_participant():
    return _default_context.get_participant()


def get_domain_id() -> int:
    return _default_context.get_domain_id()


def track_entity(entity: Any):
    _default_context.track_entity(entity)


def untrack_entity(entity: Any):
    _default_context.untrack_entity(entity)
