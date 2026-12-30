import subprocess
import sys
import unittest
from array import array
from importlib.util import find_spec
from types import SimpleNamespace

from rclpy.parameter import Parameter, get_parameter_value, parameter_value_to_python
from rcl_interfaces.msg import Parameter as ParameterMsg, ParameterValue
from lwrclpy.message_utils import clone_message, expose_callable_fields


class ParameterMessageTests(unittest.TestCase):
    def test_generated_message_round_trip(self):
        values = [None, False, -(2**60), 1.25, "温度", [b"\x00", b"\xff"],
                  [True, False], [-(2**60), 123], [1.25, -2.5], ["a", "b"]]
        for code, value in enumerate(values):
            with self.subTest(value=value):
                parameter = Parameter("sensor.value", value=value)
                standalone = parameter.get_parameter_value()
                self.assertIsInstance(standalone, ParameterValue)
                self.assertEqual(standalone.type, code)
                self.assertEqual(parameter_value_to_python(standalone), value)
                msg = parameter.to_parameter_msg()
                self.assertIsInstance(msg, ParameterMsg)
                self.assertEqual(msg.name, "sensor.value")
                self.assertEqual(msg.value.type, code)
                restored = Parameter.from_parameter_msg(msg)
                self.assertEqual(restored.name, parameter.name)
                self.assertEqual(restored.type_, code)
                self.assertEqual(restored.value, value)
                # Read native storage without any instance-level proxies.
                raw = ParameterMsg.value(msg)
                self.assertEqual(raw.type(), code)
                self.assertEqual(parameter_value_to_python(raw), value)
                copied = clone_message(msg, ParameterMsg)
                self.assertEqual(Parameter.from_parameter_msg(copied).value, value)

    def test_empty_arrays_keep_their_type(self):
        for code in range(5, 10):
            param = Parameter("empty", Parameter.Type(code), [])
            restored = Parameter.from_parameter_msg(param.to_parameter_msg())
            self.assertEqual(restored.type_, code)
            self.assertEqual(restored.value, [])

    def test_array_conversion(self):
        for value, expected in [(array("i", [1, -2]), [1, -2]),
                                (array("f", [1.0, -2.0]), [1.0, -2.0]),
                                (b"\x01\x02", [b"\x01", b"\x02"])]:
            msg = Parameter("p", value=value).get_parameter_value()
            self.assertEqual(parameter_value_to_python(msg), expected)
        self.assertFalse(Parameter.Type.BYTE_ARRAY.check([b"abc"]))
        with self.assertRaises(OverflowError):
            Parameter("overflow", value=[2**63]).to_parameter_msg()

    def test_native_and_attribute_access(self):
        msg = Parameter("p", value=1).to_parameter_msg()
        msg.value.integer_value = 7
        self.assertEqual(ParameterMsg.value(msg).integer_value(), 7)
        msg.value().integer_value(8)
        self.assertEqual(msg.value.integer_value, 8)
        self.assertEqual(Parameter.from_parameter_msg(msg).value, 8)
        msg.value = Parameter("replacement", value="ok").get_parameter_value()
        self.assertEqual(ParameterMsg.value(msg).string_value(), "ok")
        self.assertEqual(Parameter.from_parameter_msg(msg).value, "ok")
        plain = SimpleNamespace(name="enabled", value=SimpleNamespace(type=1, bool_value=True))
        self.assertIs(Parameter.from_parameter_msg(plain).value, True)

    def test_exposed_numeric_buffers(self):
        raw = ParameterValue()
        raw.type(7)
        raw.integer_array_value([1, -(2**40)])
        expose_callable_fields(raw)
        self.assertEqual(parameter_value_to_python(raw), [1, -(2**40)])

    def test_parameter_value_array_setters_in_subprocess(self):
        # Older bindings abort instead of raising for a sequence of bytes.
        # Exercise all three assignment paths without taking down the suite.
        code = """
from array import array
from rclpy.parameter import parameter_value_to_python
from rcl_interfaces.msg import ParameterValue
from lwrclpy.message_utils import expose_callable_fields
for code, field, values in [
    (5, "byte_array_value", [b'\\x01', b'\\xff']),
    (7, "integer_array_value", array("i", [1, -2])),
    (8, "double_array_value", array("f", [0.5, -1.5])),
]:
    msg = ParameterValue(type=code, **{field: values})
    assert parameter_value_to_python(msg) == list(values)
    getattr(msg, field)(values[:1])
    assert parameter_value_to_python(msg) == list(values[:1])
    expose_callable_fields(msg)
    setattr(msg, field, values * 2)
    assert list(getattr(msg, field)) == list(values * 2)
    assert parameter_value_to_python(msg) == list(values * 2)
"""
        result = subprocess.run([sys.executable, "-X", "faulthandler", "-c", code],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_array_setters_reject_invalid_input(self):
        msg = ParameterValue(type=7, integer_array_value=[1])
        with self.assertRaises(OverflowError):
            msg.integer_array_value = [2**63]
        with self.assertRaises(ValueError):
            msg.integer_array_value(b"short")
        with self.assertRaises(ValueError):
            ParameterValue(byte_array_value=[b"bad"])
        self.assertEqual(parameter_value_to_python(msg), [1])

    def test_invalid_type(self):
        value = ParameterValue()
        value.type(99)
        with self.assertRaises(RuntimeError):
            parameter_value_to_python(value)

    @unittest.skipUnless(find_spec("yaml"), "YAML arguments require PyYAML")
    def test_parse_parameter_argument(self):
        for text, expected in [("true", True), ("42", 42), ("1.5", 1.5),
                               ("'42'", "42"), ("[1, 2]", [1, 2]),
                               ("[1, hello]", "[1, hello]"), ("", "")]:
            self.assertEqual(parameter_value_to_python(get_parameter_value(text)), expected)
