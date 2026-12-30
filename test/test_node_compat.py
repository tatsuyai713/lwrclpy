import unittest
from rclpy.context import Context

from rclpy.clock import Clock, ClockChange, ClockType, JumpThreshold
from rclpy.duration import Duration
from rclpy.node import Node
from rclpy.parameter import Parameter
from rclpy.time import Time


class TimeTests(unittest.TestCase):
    def test_arithmetic(self):
        stamp = Time(seconds=1, nanoseconds=1)
        delta = Duration(nanoseconds=2)
        self.assertEqual((stamp - delta).seconds_nanoseconds(), (0, 999999999))
        self.assertEqual(delta + stamp, stamp + delta)
        self.assertEqual(stamp - (stamp - delta), delta)
        with self.assertRaises(ValueError):
            Time() - delta
        with self.assertRaises(OverflowError):
            Time(nanoseconds=2**63)

    def test_clock_mismatch(self):
        stamp = Time(clock_type=ClockType.ROS_TIME)
        with self.assertRaises(TypeError):
            stamp < Time()
        with self.assertRaises(TypeError):
            stamp - Time()

    def test_time_jump_threshold_and_order(self):
        clock = Clock(clock_type=ClockType.ROS_TIME)
        events = []
        threshold = JumpThreshold(min_forward=Duration(seconds=2), min_backward=Duration(seconds=-1),
                                  on_clock_change=False)
        with clock.create_jump_callback(
            threshold, pre_callback=lambda: events.append(clock.now().nanoseconds),
            post_callback=lambda jump: events.append(jump.delta.nanoseconds),
        ):
            for sec in (1, 2, 4, 3):
                clock.set_ros_time_override(Time(seconds=sec))
        clock.set_ros_time_override(Time(seconds=10))
        self.assertEqual(events, [2_000_000_000, 2_000_000_000, 4_000_000_000, -1_000_000_000])

    def test_clock_activation_and_deactivation(self):
        clock = Clock(clock_type=ClockType.ROS_TIME)
        events = []
        with clock.create_jump_callback(JumpThreshold(), post_callback=events.append):
            clock.set_ros_time_override(Time())
            clock.set_ros_time_override(Time(seconds=1))
            clock.clear_ros_time_override()
        self.assertEqual([e.clock_change for e in events],
                         [ClockChange.ROS_TIME_ACTIVATED, ClockChange.ROS_TIME_DEACTIVATED])

    def test_message_roundtrip(self):
        stamp = Time(seconds=2, nanoseconds=12, clock_type=ClockType.ROS_TIME)
        self.assertEqual(Time.from_msg(stamp.to_msg()), stamp)
        delta = Duration(nanoseconds=-1)
        self.assertEqual(Duration.from_msg(delta.to_msg()), delta)
        with self.assertRaises(TypeError):
            Time.from_msg(delta.to_msg())
        with self.assertRaises(TypeError):
            Duration.from_msg(stamp.to_msg())


class NodeTests(unittest.TestCase):
    def make_node(self, **kwargs):
        context = Context()
        context.init()
        self.addCleanup(context.try_shutdown)
        node = Node("test", context=context, **kwargs)
        self.addCleanup(node.destroy_node)
        return node

    def test_typed_parameter(self):
        self.assertEqual(Parameter("a", Parameter.Type.INTEGER, 3).value, 3)
        self.assertEqual(Parameter("b", value=False).type_, Parameter.Type.BOOL)
        self.assertEqual(Parameter("c", type_=Parameter.Type.STRING_ARRAY, value=[]).value, [])
        self.assertEqual(Parameter("d", 2.5).type_, Parameter.Type.DOUBLE)
        with self.assertRaises(ValueError):
            Parameter("a", Parameter.Type.INTEGER, "3")

    def test_override_and_prefix(self):
        node = self.make_node(parameter_overrides=[Parameter("cam.gain", 3), Parameter("b", 5)])
        self.assertFalse(node.has_parameter("cam.gain"))
        gain, = node.declare_parameters("cam", [("gain", 1)])
        self.assertEqual(gain.value, 3)
        self.assertEqual(node.declare_parameter("b", 1, ignore_override=True).value, 1)
        self.assertEqual(node.get_parameters_by_prefix("cam"), {"gain": gain})
        self.assertEqual(node.get_parameter_or("missing").type_, Parameter.Type.NOT_SET)

    def test_automatic_declaration_is_limited_to_overrides(self):
        node = self.make_node(parameter_overrides=[Parameter("gain", 2)],
                              automatically_declare_parameters_from_overrides=True,
                              allow_undeclared_parameters=False)
        self.assertEqual(node.get_parameter("gain").value, 2)
        self.assertFalse(node.set_parameters_atomically([("gain", 1), ("other", 1)]).successful)
        self.assertEqual(node.get_parameter("gain").value, 2)

    def test_destroy_checks_owner_and_releases_queued_work(self):
        node = self.make_node()
        other = self.make_node()
        guard = node.create_guard_condition(lambda: self.fail("destroyed callback"))
        guard.trigger()
        self.assertFalse(other.destroy_guard_condition(guard))
        self.assertTrue(node.destroy_guard_condition(guard))
        self.assertFalse(node.destroy_guard_condition(guard))
        self.assertIsNone(node._pop_callback())
        self.assertEqual(node.get_clock().clock_type, ClockType.ROS_TIME)

    def test_declared_types_and_ranges(self):
        from lwrclpy import IntegerRange, ParameterDescriptor
        node = self.make_node(parameter_overrides=[Parameter("wrong", "text")])
        with self.assertRaises(ValueError):
            node.declare_parameter("wrong", 0)
        descriptor = ParameterDescriptor(integer_range=[IntegerRange(0, 10, 1)])
        node.declare_parameter("n", Parameter.Type.INTEGER, descriptor)
        self.assertFalse(node.set_parameter("n", "text").successful)
        self.assertFalse(node.set_parameter("n", 11).successful)
        self.assertTrue(node.set_parameter("n", 2).successful)
        with self.assertRaises(ValueError):
            node.get_clock().sleep_until(Time())

    def test_wire_limits_and_accessor_compatibility(self):
        for cls in (Time, Duration):
            with self.assertRaises(OverflowError):
                cls(seconds=2**31).to_msg()
            msg = cls(seconds=3).to_msg()
            self.assertEqual(msg.sec, 3)
            msg.sec(2)
            self.assertEqual(msg.sec(), 2)
