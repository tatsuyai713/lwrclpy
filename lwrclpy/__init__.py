import os
import warnings
from ._bootstrap_fastdds import ensure_fastdds
ensure_fastdds()

# Optional: patch SWIG-generated msg classes for attribute-style access.
# Disabled by default for stability; set LWRCLPY_PATCH_MSG_ATTRS=1 to enable.
if os.environ.get("LWRCLPY_PATCH_MSG_ATTRS") == "1":
    try:
        from .compat import patch_known_message_modules, patch_loaded_msg_modules
        patch_known_message_modules()
        patch_loaded_msg_modules()
    except Exception:
        warnings.warn("Failed to apply lwrclpy message attribute compatibility patches", RuntimeWarning, stacklevel=2)

# Eager compatibility patching imports generated message packages.  Keep that
# opt-in so ``import lwrclpy`` mirrors rclpy and does not load message modules.
if os.environ.get("LWRCLPY_EAGER_COMPAT_PATCHES") == "1":
    try:
        from .compat import patch_kwargs_for_common_interfaces
        patch_kwargs_for_common_interfaces()
    except Exception:
        warnings.warn("Failed to apply lwrclpy eager compatibility patches", RuntimeWarning, stacklevel=2)

from .context import init, ok, get_participant, get_domain_id, try_shutdown, Context
from .context import shutdown as _context_shutdown

def shutdown(*, force_exit: bool = False):
    """Shutdown lwrclpy.

    The default mirrors rclpy and performs a normal Python shutdown path.
    ``force_exit=True`` remains available for applications that explicitly need
    to bypass Python cleanup to work around native Fast DDS teardown issues.
    """
    _context_shutdown(force_exit=force_exit)
from .executors import spin, spin_once, spin_some, spin_until_future_complete, SingleThreadedExecutor, MultiThreadedExecutor
from .node import Node, Rate, create_node, create_rate
from .parameters import (
    FloatingPointRange,
    IntegerRange,
    Parameter,
    ParameterDescriptor,
    ParameterType,
    SetParametersResult,
)
from .qos import (
    QoSProfile, ReliabilityPolicy, DurabilityPolicy, HistoryPolicy, LivelinessPolicy,
    qos_profile_sensor_data, qos_profile_system_default, qos_profile_services_default,
    qos_profile_parameters, qos_profile_parameter_events, qos_profile_best_available,
    qos_profile_low_latency, qos_profile_high_throughput, qos_profile_bulk_reliable,
    INFINITE_DURATION,
)
from .timer import create_timer, Timer
from . import timer
from .client import Client
from .service import Service
from .future import Future
from .clock import Clock, ClockType, Time
from .duration import Duration
from .subscription import MessageInfo

# Scalar-only nodes do not need action message libraries, IPC, or the
# multiprocessing resource tracker. Preserve both root exports and modules.
_OPTIONAL_MODULES = {
    "action": ("ActionServer", "ActionClient", "GoalResponse", "CancelResponse"),
    "buffers": ("RosidlBuffer", "sequence_buffer", "data_buffer"),
    "cuda_ipc": ("CudaIpcBuffer", "CudaIpcMetadata", "get_cuda_buffer"),
    "shared_memory": ("SharedMemoryBuffer", "SharedMemoryMetadata", "get_shared_memory_buffer"),
}
_LAZY_EXPORTS = {name: module for module, names in _OPTIONAL_MODULES.items() for name in names}


def __getattr__(name):
    from importlib import import_module

    if name in _OPTIONAL_MODULES:
        return import_module(f".{name}", __name__)
    module = _LAZY_EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f".{module}", __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()).union(_OPTIONAL_MODULES, _LAZY_EXPORTS))


if os.environ.get("LWRCLPY_EAGER_SERVICE_ALIASES") == "1":
    try:
        from .service_aliases import install_service_aliases as _install_service_aliases
        _install_service_aliases()
    except Exception:
        warnings.warn("Failed to install lwrclpy service aliases", RuntimeWarning, stacklevel=2)

__all__ = [
    "init", "shutdown", "ok", "spin", "spin_once", "spin_some", "spin_until_future_complete",
    "SingleThreadedExecutor", "MultiThreadedExecutor", "Node", "Rate", "create_node", "create_rate",
    "Parameter", "ParameterType", "SetParametersResult",
    "ParameterDescriptor", "IntegerRange", "FloatingPointRange",
    "QoSProfile", "ReliabilityPolicy", "DurabilityPolicy", "HistoryPolicy", "LivelinessPolicy",
    "qos_profile_sensor_data", "qos_profile_system_default", "qos_profile_services_default",
    "qos_profile_parameters", "qos_profile_parameter_events", "qos_profile_best_available",
    "qos_profile_low_latency", "qos_profile_high_throughput", "qos_profile_bulk_reliable",
    "INFINITE_DURATION",
    "create_timer", "Timer", "Client", "Service",
    "timer", "ActionServer", "ActionClient", "GoalResponse", "CancelResponse",
    "Future", "Clock", "ClockType", "Time", "Duration", "MessageInfo",
    "get_participant", "get_domain_id", "try_shutdown", "Context",
    "RosidlBuffer", "sequence_buffer", "data_buffer",
    "CudaIpcBuffer", "CudaIpcMetadata", "get_cuda_buffer",
    "SharedMemoryBuffer", "SharedMemoryMetadata", "get_shared_memory_buffer",
]
