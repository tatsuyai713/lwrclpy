"""Clock waits must respect the owning node and explicit context."""

import threading
import unittest

from rclpy.clock import Clock, ClockType
from rclpy.context import Context
from rclpy.duration import Duration
from rclpy.node import Node
from rclpy.time import Time


class ClockContextTests(unittest.TestCase):
    def setUp(self):
        self.context = Context()
        self.context.init()
        self.addCleanup(self.context.try_shutdown)
        self.clock = Node("clock_context", context=self.context).get_clock()

    def test_node_clock_uses_own_context(self):
        self.assertTrue(self.clock.sleep_for(Duration(nanoseconds=1)))
        self.context.shutdown()
        self.assertFalse(self.clock.sleep_until(self.clock.now()))

    def test_explicit_context_takes_precedence(self):
        stopped = Context()
        stopped.init()
        stopped.shutdown()
        self.assertFalse(self.clock.sleep_for(Duration(), context=stopped))
        self.assertFalse(self.clock.sleep_until(self.clock.now(), context=stopped))
        other = Clock(context=stopped)
        self.assertTrue(other.sleep_until(other.now(), context=self.context))
        self.assertTrue(other.sleep_for(Duration(nanoseconds=1), context=self.context))

    def test_simulation_wait_interrupted_by_shutdown_or_source_change(self):
        for shutdown in (False, True):
            with self.subTest(shutdown=shutdown):
                self.clock.set_ros_time_override(Time())
                started = threading.Event()
                result = []

                def wait():
                    with self.clock._time_update_condition:
                        started.set()
                        result.append(self.clock.sleep_until(
                            Time(seconds=60, clock_type=ClockType.ROS_TIME)))

                thread = threading.Thread(target=wait, daemon=True)
                thread.start()
                self.assertTrue(started.wait(1))
                if shutdown:
                    self.context.shutdown()
                else:
                    self.clock.clear_ros_time_override()
                thread.join(1)
                self.assertEqual(result, [False])
