"""Conversion regressions for native copy and cached field exposure."""
import subprocess
import sys
import unittest
from unittest.mock import patch

import rclpy  # noqa: F401 - install generated message compatibility
from nav_msgs.msg import Odometry
from sensor_msgs.msg import Image, LaserScan
from std_msgs.msg import String

from lwrclpy.message_utils import clone_message, expose_callable_fields


class MessageConversionTests(unittest.TestCase):
    def test_optional_exports_load_on_demand(self):
        subprocess.run([sys.executable, "-c", """
import sys
import rclpy
import lwrclpy
from std_msgs.msg import Int32
assert "lwrclpy.action" not in sys.modules
assert "lwrclpy.shared_memory" not in sys.modules
assert "lwrclpy.cuda_ipc" not in sys.modules
assert set(lwrclpy.__all__) <= set(dir(lwrclpy))
from lwrclpy import ActionClient, get_shared_memory_buffer, CudaIpcBuffer
assert ActionClient is lwrclpy.action.ActionClient
assert get_shared_memory_buffer is lwrclpy.shared_memory.get_shared_memory_buffer
assert CudaIpcBuffer is lwrclpy.cuda_ipc.CudaIpcBuffer
"""], check=True, timeout=60)

    def test_native_copy_is_independent(self):
        source = Odometry()
        source.child_frame_id("camera")
        source.pose().pose().position().x(4.5)
        with patch("lwrclpy.message_utils._get_value", side_effect=AssertionError("slow path")):
            copy = clone_message(source, Odometry)
        self.assertEqual(copy, source)
        copy.child_frame_id("new")
        copy.pose().pose().position().x(8.0)
        self.assertEqual(source.child_frame_id(), "camera")
        self.assertEqual(source.pose().pose().position().x(), 4.5)

    def test_native_copy_keeps_separate_image_data(self):
        source = Image()
        source.data(b"first")
        copy = clone_message(source, Image)
        source.data(b"later")
        self.assertEqual(bytes(copy.data()), b"first")

    def test_shadowed_fields_take_precedence(self):
        msg = Image()
        msg.width(1)
        msg.data(b"before")
        object.__setattr__(msg, "width", 2)
        object.__setattr__(msg, "data", b"after")
        copy = clone_message(msg, Image)
        self.assertEqual(copy.width(), 2)
        self.assertEqual(bytes(copy.data()), b"after")

    def test_unsupported_copy_overload_falls_back(self):
        class DefaultOnly:
            __swig_destroy__ = None

            def __init__(self, *args):
                self.this = [0]  # Models a binding silently ignoring its copy argument.

            def count(self, *args):
                if args:
                    self.this[0] = args[0]
                return self.this[0]

        source = DefaultOnly()
        source.count(27)
        self.assertEqual(clone_message(source, DefaultOnly).count(), 27)

    def test_repeated_exposure_preserves_views_and_proxies(self):
        msg = LaserScan()
        msg.angle_min(-0.5)
        msg.ranges([1.0, 3.5])
        expose_callable_fields(msg)
        angle, ranges = msg.angle_min, msg.ranges
        expose_callable_fields(msg)
        self.assertIs(msg.angle_min, angle)
        self.assertIs(msg.ranges, ranges)
        self.assertEqual(msg.angle_min(), -0.5)
        self.assertEqual(list(msg.ranges), [1.0, 3.5])

    def test_cached_fields_honor_instance_buffer_helpers(self):
        expose_callable_fields(String())
        msg = String()
        msg._lwrclpy_data_memoryview = lambda: memoryview(b"override")
        expose_callable_fields(msg)
        self.assertEqual(bytes(msg.data), b"override")
