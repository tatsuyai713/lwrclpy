from __future__ import annotations
from array import array
from dataclasses import dataclass, field
from enum import IntEnum
from functools import lru_cache
from typing import Any, Sequence

from .message_utils import _ValueProxy, _assign_required, _get_value


PARAMETER_SEPARATOR_STRING = "."


class ParameterType(IntEnum):
    NOT_SET = 0
    BOOL = 1
    INTEGER = 2
    DOUBLE = 3
    STRING = 4
    BYTE_ARRAY = 5
    BOOL_ARRAY = 6
    INTEGER_ARRAY = 7
    DOUBLE_ARRAY = 8
    STRING_ARRAY = 9

    @classmethod
    def from_parameter_value(cls, value):
        return _infer_type(value)

    def check(self, value):
        if isinstance(value, (list, tuple, array)) and not value:
            return self >= ParameterType.BYTE_ARRAY
        try:
            return _infer_type(value) == self
        except TypeError:
            return False


def _infer_type(value: Any) -> ParameterType:
    """Infer a ParameterType from a Python value (best-effort)."""
    if value is None:
        return ParameterType.NOT_SET
    if isinstance(value, bool):
        return ParameterType.BOOL
    if isinstance(value, int) and not isinstance(value, bool):
        return ParameterType.INTEGER
    if isinstance(value, float):
        return ParameterType.DOUBLE
    if isinstance(value, str):
        return ParameterType.STRING
    if isinstance(value, (bytes, bytearray, memoryview)):
        return ParameterType.BYTE_ARRAY
    if isinstance(value, (list, tuple, array)):
        if not value:
            return ParameterType.BYTE_ARRAY
        if all(isinstance(v, bool) for v in value):
            return ParameterType.BOOL_ARRAY
        if all(isinstance(v, int) and not isinstance(v, bool) for v in value):
            return ParameterType.INTEGER_ARRAY
        if all(isinstance(v, float) for v in value):
            return ParameterType.DOUBLE_ARRAY
        if all(isinstance(v, str) for v in value):
            return ParameterType.STRING_ARRAY
        if all(isinstance(v, (bytes, bytearray, memoryview)) and len(bytes(v)) == 1 for v in value):
            return ParameterType.BYTE_ARRAY
    raise TypeError(f"Unsupported parameter value: {value!r}")


_VALUE_FIELDS = {t: t.name.lower() + "_value" for t in ParameterType if t != ParameterType.NOT_SET}
_PARAMETER_FIELDS = [("type", None)] + [(field, t) for t, field in _VALUE_FIELDS.items()]


@lru_cache(maxsize=1)
def _message_types():
    # Keep generated bindings optional until a conversion is requested.
    from rcl_interfaces.msg import Parameter as ParameterMsg, ParameterValue
    return ParameterMsg, ParameterValue


def _read_field(msg, name):
    if name in ("integer_array_value", "double_array_value", "byte_array_value"):
        # Access native vectors through their buffer instead of constructing
        # one SWIG iterator object per element.
        return _get_value(msg, name)
    field = getattr(msg, name)
    return field() if callable(field) else field


def _decode_array(type_, value):
    if type_ == ParameterType.BYTE_ARRAY:
        return [bytes((v,)) if isinstance(v, int) else bytes(v) for v in value]
    if isinstance(value, memoryview) and value.format == "B":
        if type_ == ParameterType.INTEGER_ARRAY:
            value = value.cast("q")
        elif type_ == ParameterType.DOUBLE_ARRAY:
            value = value.cast("d")
    return list(value)


def _encode_array(type_, value):
    # Hand generated setters plain, correctly typed sequences. In particular
    # passing array('i') as a packed int64 buffer changes the element width.
    if type_ == ParameterType.BYTE_ARRAY:
        if isinstance(value, (bytes, bytearray, memoryview)):
            return bytes(value)
        if all(isinstance(item, int) for item in value):
            return bytes(value)
        if not type_.check(value):
            raise ValueError("Byte array elements must be single bytes")
        return b"".join(bytes(item) for item in value)
    if type_ in (ParameterType.INTEGER_ARRAY, ParameterType.DOUBLE_ARRAY):
        code = "q" if type_ == ParameterType.INTEGER_ARRAY else "d"
        if isinstance(value, (bytes, bytearray, memoryview)):
            view = memoryview(value)
            if view.format in ("B", code):
                if view.nbytes % 8:
                    raise ValueError("Packed parameter data must contain whole 64-bit elements")
                return view if view.c_contiguous else view.tobytes()
        if isinstance(value, array) and value.typecode == code:
            return value
        # array() performs checked conversion, including int64 overflow, and
        # yields exactly the element width consumed by the native setter.
        return array(code, value)
    return list(value)


def _parameter_array_accessor(accessor, type_):
    """Normalize before entering SWIG, whose buffer setters can abort on lists."""
    def field(instance, *args):
        if not args:
            return accessor(instance)
        if len(args) != 1:
            raise TypeError("Expected a single parameter array")
        return accessor(instance, _encode_array(type_, args[0]))
    return field


class _ParameterMessageValue(_ValueProxy):
    """Forward nested attribute writes to the generated ParameterValue."""

    def __call__(self, *args):
        if not args:
            return self._v
        owner = self._v._parameter_owner
        return type(owner).value(owner, *args)

    def __setattr__(self, name, value):
        if name == "_v":
            object.__setattr__(self, name, value)
        else:
            setattr(self._v, name, value)


class _ParameterField(_ValueProxy):
    """Read live SWIG fields as Python values while preserving field() calls."""

    __slots__ = ("_accessor", "_type")

    def __init__(self, accessor, type_=None):
        self._accessor = accessor
        self._type = type_

    @property
    def _v(self):
        value = self._accessor()
        if self._type is not None and self._type >= ParameterType.BYTE_ARRAY:
            return _decode_array(self._type, value)
        return value

    def __call__(self, *args):
        if self._type is not None and self._type >= ParameterType.BYTE_ARRAY:
            if args:
                return self._accessor(_encode_array(self._type, args[0]))
            # SWIG vector methods are not message fields: return a plain
            # sequence so subsequent message copies do not inspect them.
            if self._type == ParameterType.BYTE_ARRAY:
                return bytes(self._accessor())
            return list(self._accessor())
        return self._accessor(*args)


def _expose_fields(msg, fields):
    for name, type_ in fields:
        accessor = getattr(msg, name)
        if callable(accessor) and not isinstance(accessor, _ValueProxy):
            object.__setattr__(msg, name, _ParameterField(accessor, type_))


def parameter_value_to_python(parameter_value):
    """Decode the active member of a generated rcl_interfaces/ParameterValue."""
    code = _read_field(parameter_value, "type")
    try:
        type_ = ParameterType(code)
    except ValueError as exc:
        raise RuntimeError(f"unexpected parameter type {code}") from exc
    if type_ == ParameterType.NOT_SET:
        return None
    value = _read_field(parameter_value, _VALUE_FIELDS[type_])
    return _decode_array(type_, value) if type_ >= ParameterType.BYTE_ARRAY else value


def get_parameter_value(string_value: str):
    """Parse a parameter argument using ROS YAML scalar and sequence rules."""
    import yaml

    try:
        value = yaml.safe_load(string_value)
    except yaml.YAMLError:
        value = string_value
    if isinstance(value, list) and not value:
        return Parameter("", Parameter.Type.BOOL_ARRAY, []).get_parameter_value()
    if not isinstance(value, (bool, int, float, str, list)):
        value = string_value
    try:
        parameter = Parameter("", value=value)
    except TypeError:
        parameter = Parameter("", value=string_value)
    return parameter.get_parameter_value()


_MISSING = object()


class Parameter:
    """Lightweight rclpy.Parameter lookalike used for declare/get/set."""

    Type = ParameterType

    def __init__(self, name: str, type_=None, value: Any = _MISSING):
        # Preserve the original two-argument Parameter(name, value) shorthand.
        if value is _MISSING:
            if isinstance(type_, ParameterType):
                value = None
            else:
                value, type_ = type_, None
        if type_ is None:
            type_ = _infer_type(value)
        elif not isinstance(type_, ParameterType):
            raise TypeError("type_ must be a Parameter.Type")
        elif value is not None and not type_.check(value):
            raise ValueError(f"Parameter {name!r} does not match {type_.name}")
        self._name = name
        self._type = type_
        self._value = value

    @property
    def name(self) -> str:
        return self._name

    @property
    def value(self) -> Any:
        return self._value

    @property
    def type(self) -> ParameterType:
        return self._type

    # rclpy uses type_ to avoid shadowing builtins; offer both.
    @property
    def type_(self) -> ParameterType:
        return self._type

    def _fill_value(self, msg):
        if self.type_ == ParameterType.INTEGER and self.value is not None:
            if not -(2**63) <= self.value < 2**63:
                raise OverflowError("Integer parameter must fit in signed int64")
        _assign_required(msg, "type", int(self.type_))
        if self.value is not None:
            value = self.value
            if self.type_ >= ParameterType.BYTE_ARRAY:
                value = _encode_array(self.type_, value)
            _assign_required(msg, _VALUE_FIELDS[self.type_], value)
        _expose_fields(msg, _PARAMETER_FIELDS)
        return msg

    def get_parameter_value(self):
        _, ParameterValue = _message_types()
        return self._fill_value(ParameterValue())

    def to_parameter_msg(self):
        ParameterMsg, _ = _message_types()
        msg = ParameterMsg()
        _assign_required(msg, "name", self.name)
        # The SWIG getter returns a reference into the parent message. Fill
        # that storage directly, avoiding a second copy of array parameters.
        value = self._fill_value(_read_field(msg, "value"))
        if callable(msg.value):
            value._parameter_owner = msg
            object.__setattr__(msg, "value", _ParameterMessageValue(value))
        _expose_fields(msg, [("name", None)])
        return msg

    @classmethod
    def from_parameter_msg(cls, param_msg):
        value = _read_field(param_msg, "value")
        type_ = ParameterType(_read_field(value, "type"))
        return cls(_read_field(param_msg, "name"), type_, parameter_value_to_python(value))

    def __repr__(self) -> str:
        return f"Parameter(name={self._name!r}, type={self._type.name}, value={self._value!r})"


class SetParametersResult:
    """Simple result object mimicking rcl_interfaces.msg.SetParametersResult."""

    def __init__(self, successful: bool = True, reason: str = ""):
        self.successful = bool(successful)
        self.reason = reason

    def __bool__(self) -> bool:
        return self.successful


@dataclass
class IntegerRange:
    from_value: int = 0
    to_value: int = 0
    step: int = 0


@dataclass
class FloatingPointRange:
    from_value: float = 0.0
    to_value: float = 0.0
    step: float = 0.0


@dataclass
class ParameterDescriptor:
    name: str = ""
    type: int = ParameterType.NOT_SET
    description: str = ""
    additional_constraints: str = ""
    read_only: bool = False
    integer_range: Sequence[IntegerRange] = field(default_factory=list)
    floating_point_range: Sequence[FloatingPointRange] = field(default_factory=list)
    dynamic_typing: bool = False


def coerce_parameter(obj: Any) -> Parameter:
    """Accept a Parameter or (name, value) pair and return a Parameter."""
    if isinstance(obj, Parameter):
        return obj
    if isinstance(obj, tuple) and len(obj) == 2:
        return Parameter(obj[0], obj[1])
    raise TypeError("set_parameters expects Parameter or (name, value) tuples")
