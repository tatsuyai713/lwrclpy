"""Timer callback metadata and ROS clock scheduling."""

import unittest

from rclpy.clock import Clock, ClockType, JumpThreshold
from rclpy.duration import Duration
from rclpy.context import Context
from rclpy.executors import SingleThreadedExecutor
from rclpy.node import Node
from rclpy.time import Time
from rclpy.timer import TimerInfo


class TimerInfoTests(unittest.TestCase):
    def setUp(self):
        context = Context()
        context.init()
        self.addCleanup(context.try_shutdown)
        self.node = Node('timer_info', context=context)
        self.addCleanup(self.node.destroy_node)
        self.executor = SingleThreadedExecutor(context=context)
        self.addCleanup(self.executor.shutdown)
        self.executor.add_node(self.node)
        self.clock = self.node.get_clock()
        self.clock.set_ros_time_override(Time())

    def test_simulated_time_and_late_execution(self):
        calls = []

        def callback(info: TimerInfo):
            calls.append(info)

        timer = self.node.create_timer(1, callback)
        self.assertIs(timer.clock, self.clock)
        self.clock.set_ros_time_override(Time(seconds=3.5))
        self.executor.spin_once(timeout_sec=1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].expected_call_time, Time(seconds=1, clock_type=ClockType.ROS_TIME))
        self.assertEqual(calls[0].actual_call_time, self.clock.now())
        self.assertEqual(timer.time_until_next_call(), 500_000_000)
        self.assertTrue(self.node.destroy_timer(timer))
        self.assertEqual(self.clock._time_jump_callbacks, [])

    def test_callback_observes_next_deadline(self):
        states = []

        def callback():
            states.append((timer.is_ready(), timer.time_until_next_call()))

        timer = self.node.create_timer(1, callback)
        self.clock.set_ros_time_override(Time(seconds=1))
        self.executor.spin_once(timeout_sec=1)
        self.clock.set_ros_time_override(Time(seconds=3.5))
        self.executor.spin_once(timeout_sec=1)
        self.assertEqual(states, [(False, 1_000_000_000), (False, 500_000_000)])

    def test_failing_jump_callbacks_still_wake_timers(self):
        events = []

        def first(jump):
            events.append('first')
            raise ValueError('first failure')

        def second(delta):
            events.append('second')
            raise RuntimeError('second failure')

        threshold = JumpThreshold(min_forward=Duration(nanoseconds=1))
        with self.clock.create_jump_callback(threshold, post_callback=first):
            self.clock.add_time_jump_callback(second)
            self.node.create_timer(1, lambda: events.append('timer'))
            with self.assertRaisesRegex(ValueError, 'first failure'):
                self.clock.set_ros_time_override(Time(seconds=1))
            self.executor.spin_once(timeout_sec=1)
        self.assertEqual(events, ['first', 'second', 'timer'])

    def test_callback_replacement_and_defaults(self):
        calls = []
        timer = self.node.create_timer(1, lambda label='camera': calls.append(label))
        self.clock.set_ros_time_override(Time(seconds=1))
        self.executor.spin_once(timeout_sec=1)

        async def callback(*, stamp: 'TimerInfo'):
            calls.append(stamp.actual_call_time)

        timer.callback = callback
        self.clock.set_ros_time_override(Time(seconds=2))
        self.executor.spin_once(timeout_sec=1)
        self.assertEqual(calls, ['camera', self.clock.now()])

    def test_external_clock_rewinds_and_source_changes(self):
        clock = Clock(clock_type=ClockType.ROS_TIME)
        calls = []
        timer = self.node.create_timer(10, lambda: calls.append(clock.now()), clock=clock)
        clock.set_ros_time_override(Time(seconds=100))
        self.assertEqual(timer.time_until_next_call(), 10_000_000_000)
        clock.set_ros_time_override(Time(seconds=5))
        clock.set_ros_time_override(Time(seconds=15))
        self.executor.spin_once(timeout_sec=1)
        self.assertEqual(calls, [clock.now()])
        clock.clear_ros_time_override()
        self.assertGreater(timer.time_until_next_call(), 0)

    def test_wall_timer_runs_while_simulated_clock_is_paused(self):
        calls = []

        def callback(info: TimerInfo):
            calls.append(info.actual_call_time.clock_type)

        paused = self.node.create_timer(0.001, callback)
        self.node.create_wall_timer(0.01, callback)
        self.executor.spin_once(timeout_sec=1)
        self.assertEqual(calls, [ClockType.STEADY_TIME])
        self.assertEqual(paused.time_until_next_call(), 1_000_000)

    def test_timestamp_validation(self):
        with self.assertRaises(ValueError):
            TimerInfo(expected_call_time=-1)
        with self.assertRaises(TypeError):
            TimerInfo(clock_type=1)
