from __future__ import annotations

from lwrclpy import (
    Node,
    Rate,
    create_node as _create_node_impl,
    create_rate as _create_rate_impl,
    Parameter,
    ParameterDescriptor,
    ParameterType,
    SetParametersResult,
    IntegerRange,
    FloatingPointRange,
    Future,
    Clock,
    ClockType,
    Time,
    Timer,
)
from lwrclpy.context import Context, get_default_context, get_domain_id
from lwrclpy.compat import patch_kwargs_for_common_interfaces


patch_kwargs_for_common_interfaces()


from .executors import (
    spin,
    spin_once,
    spin_some,
    spin_until_future_complete,
    SingleThreadedExecutor,
    MultiThreadedExecutor,
    Executor,
    ExternalShutdownException,
)
from .duration import Duration
from . import logging
from . import qos
from .callback_groups import CallbackGroup, MutuallyExclusiveCallbackGroup, ReentrantCallbackGroup


class _InitContext:
    def __init__(self, context):
        self.context = context

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.context.try_shutdown()


def init(*, args=None, context=None, domain_id=None):
    context = get_default_context() if context is None else context
    context.init(args=args, domain_id=domain_id)
    return _InitContext(context)


def shutdown(*, context=None):
    (get_default_context() if context is None else context).shutdown()


def try_shutdown(*, context=None):
    (get_default_context() if context is None else context).try_shutdown()


def ok(*, context=None) -> bool:
    return (get_default_context() if context is None else context).ok()


def create_node(name=None, **kwargs) -> Node:
    return _create_node_impl(name, **kwargs)


def create_rate(hz: float) -> Rate:
    return _create_rate_impl(hz)


__all__ = [
    "Node",
    "Context",
    "Rate",
    "init",
    "shutdown",
    "try_shutdown",
    "ok",
    "spin",
    "spin_once",
    "spin_some",
    "spin_until_future_complete",
    "SingleThreadedExecutor",
    "MultiThreadedExecutor",
    "Executor",
    "ExternalShutdownException",
    "create_node",
    "create_rate",
    "Parameter",
    "ParameterDescriptor",
    "ParameterType",
    "SetParametersResult",
    "IntegerRange",
    "FloatingPointRange",
    "Duration",
    "logging",
    "qos",
    "Future",
    "Clock",
    "ClockType",
    "Time",
    "Timer",
    "CallbackGroup",
    "MutuallyExclusiveCallbackGroup",
    "ReentrantCallbackGroup",
    "get_default_context",
    "get_domain_id",
]
