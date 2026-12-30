import io
import logging
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import patch

from rclpy import logging as ros_logging
from rclpy.logging import LoggingSeverity as Level


class LoggingTests(unittest.TestCase):
    def setUp(self):
        ros_logging.shutdown()
        self.output = io.StringIO()
        redirect = redirect_stderr(self.output)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        self.addCleanup(ros_logging.shutdown)
        self.logger = ros_logging.get_logger("robot")
        self.addCleanup(self.logger.set_level, Level.UNSET)

    def test_level_inheritance_and_names(self):
        child = self.logger.get_child("arm")
        self.assertEqual(child.name, "robot.arm")
        self.assertEqual(ros_logging.get_logger_level(child.name), Level.UNSET)
        self.assertEqual(child.get_effective_level(), Level.INFO)
        self.assertFalse(child.debug("hidden"))
        self.logger.set_level(Level.WARN)
        self.assertFalse(child.is_enabled_for(Level.INFO))
        self.assertTrue(child.log("warning", Level.WARN))
        self.assertTrue(child.fatal("failure"))
        self.assertEqual(self.output.getvalue().splitlines(), [
            "[WARN] [robot.arm]: warning", "[FATAL] [robot.arm]: failure"])
        with self.assertRaises(ValueError):
            self.logger.get_child("")

    def test_independent_call_sites_and_changing_text(self):
        self.assertEqual([self.logger.info(str(i), once=True) for i in range(3)],
                         [True, False, False])
        self.assertTrue(self.logger.info("0", once=True))
        self.assertEqual([self.logger.warn_once(str(i)) for i in range(2)], [True, False])
        self.assertEqual([self.logger.info_skipfirst(str(i)) for i in range(2)], [False, True])
        self.assertEqual([self.logger.info("x", skip_first=True, once=True) for _ in range(3)],
                         [False, True, False])

    def test_disabled_calls_do_not_consume_once(self):
        def emit():
            return self.logger.debug("hello", once=True)
        self.assertFalse(emit())
        self.logger.set_level(Level.DEBUG)
        self.assertTrue(emit())
        self.assertFalse(emit())

    def test_throttle(self):
        with patch("lwrclpy.logging.time.monotonic_ns", side_effect=[0, 1, 10**9]):
            emitted = [self.logger.info_throttle(1, str(i)) for i in range(3)]
        self.assertEqual(emitted, [True, False, True])
        clock = SimpleNamespace(now=lambda: SimpleNamespace(nanoseconds=10**10))
        emitted = [self.logger.info(str(i), throttle_duration_sec=1,
                                    throttle_time_source_type=clock) for i in range(2)]
        self.assertEqual(emitted, [True, False])

    def test_legacy_arguments_and_reinitialization(self):
        child = self.logger.get_child(suffix="camera")
        child.set_level("INFO")
        ros_logging.shutdown()
        ros_logging.initialize()
        self.assertTrue(child.log(level=20, message="restarted"))
        self.assertIn("[INFO] [robot.camera]: restarted", self.output.getvalue())

    def test_host_logger_unchanged(self):
        host = logging.getLogger("robot")
        self.assertNotIn(self.logger._logger, (host, logging.getLogger()))
        self.assertTrue(self.logger.log(logging.INFO, "value %s", 42))
        self.assertIn("value 42", self.output.getvalue())
