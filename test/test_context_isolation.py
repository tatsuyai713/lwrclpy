"""Context lifetime and domain isolation, including local SHM metadata."""
import os
import tempfile
import unittest
from unittest.mock import patch

import rclpy
from rclpy.context import Context
from rclpy.executors import SingleThreadedExecutor
from std_msgs.msg import String, Int32
from std_srvs.srv import SetBool

from lwrclpy.shared_memory import (
    SharedMemoryMetadata, count_local_shared_memory_subscribers,
    read_latest_metadata, register_local_shared_memory_subscriber, write_latest_metadata,
)


class ContextTests(unittest.TestCase):
    def test_sample_record_creation_and_collision(self):
        from lwrclpy.shared_memory import _write_sample_metadata

        metadata = SharedMemoryMetadata("rt/data", "data", "t", "block", 4, os.getpid(), 1)
        with tempfile.TemporaryDirectory() as tmp, patch("tempfile.gettempdir", return_value=tmp):
            with patch("os.replace", wraps=os.replace) as replace:
                path = _write_sample_metadata(metadata, 42, "sample1", metadata.to_json())
                replace.assert_not_called()
                metadata.token = "next"
                _write_sample_metadata(metadata, 42, "sample1", metadata.to_json())
                replace.assert_called_once()
            with open(path, encoding="utf-8") as record:
                self.assertEqual(SharedMemoryMetadata.from_json(record.read()), metadata)

    def test_default_and_explicit(self):
        default = rclpy.get_default_context()
        self.assertIs(SingleThreadedExecutor().context, default)
        context = Context()
        events = []
        with rclpy.init(context=context, domain_id=17):
            self.assertTrue(rclpy.ok(context=context))
            self.assertFalse(default.ok())
            node = rclpy.create_node("timer_only", context=context)
            guard = node.create_guard_condition(lambda: events.append("guard"))
            guard.trigger()
            rclpy.spin_once(node, timeout_sec=0.1)
            context.on_shutdown(lambda: events.append("shutdown"))
            self.assertIsNone(context._participant)
        self.assertFalse(context.ok())
        self.assertFalse(context.try_shutdown())
        self.assertEqual(events, ["guard", "shutdown"])
        with self.assertRaises(RuntimeError):
            node.create_guard_condition(lambda: None)

    def test_separate_domains(self):
        contexts = [Context(), Context()]
        for i, context in enumerate(contexts):
            context.init(domain_id=30 + i)
            self.addCleanup(context.try_shutdown)
        first, second = (rclpy.create_node("peer", context=c) for c in contexts)
        topic = f"/isolated_{os.getpid()}"
        received = []
        sub = first.create_subscription(String, topic, lambda m: received.append(str(m.data)), 10)
        pub = second.create_publisher(String, topic, 10)
        self.assertEqual(first._participant.get_domain_id(), 30)
        self.assertEqual(second._participant.get_domain_id(), 31)
        self.assertEqual(sub.get_publisher_count(), 0)
        self.assertEqual(pub._local_shared_memory_subscriber_count(), 0)
        with self.assertRaises(RuntimeError):
            second.create_publisher(Int32, topic, 10)
        rclpy.shutdown(context=contexts[0])
        self.assertTrue(contexts[1].ok())
        second.create_subscription(String, topic, lambda m: received.append(str(m.data)), 10)
        pub.publish(String(data="local"))
        for _ in range(10):
            if received:
                break
            rclpy.spin_once(second, timeout_sec=0.1)
        self.assertEqual(received, ["local"])

    def test_service_keyword_arguments(self):
        req = SetBool.Request(data=False)
        self.assertFalse(req.data)
        self.assertFalse(SetBool.Request.data(req))
        res = SetBool.Response(success=True, message="ok")
        self.assertEqual(res.message, "ok")
        self.assertEqual(SetBool.Response.message(res), "ok")
        with self.assertRaises(TypeError):
            SetBool.Request(unknown=True)

    def test_metadata_keys_preserve_topic_identity(self):
        from lwrclpy.cuda_ipc import cuda_metadata_topic
        from lwrclpy.shared_memory import shared_memory_metadata_topic

        names = ("rt/a/b", "rt/a_b", "rt/a_b_", "rt/a__b", "rt_a_b", "rt/a/b_")
        for make_topic in (cuda_metadata_topic, shared_memory_metadata_topic):
            self.assertEqual(len(set(map(make_topic, names))), len(names))
            self.assertTrue(make_topic("rt/a_b").endswith("/rt_a_b"))

    def test_shared_memory_domain_paths(self):
        metadata = SharedMemoryMetadata("topic", "data", "token", "name", 10, os.getpid(), 0)
        with tempfile.TemporaryDirectory() as directory, patch("tempfile.gettempdir", return_value=directory):
            reg = register_local_shared_memory_subscriber("topic", domain_id=7)
            try:
                write_latest_metadata(metadata, domain_id=7)
                self.assertEqual(count_local_shared_memory_subscribers("topic", domain_id=7), 1)
                self.assertEqual(read_latest_metadata("topic", "data", domain_id=7), metadata)
                for domain in (0, 8):
                    self.assertEqual(count_local_shared_memory_subscribers("topic", domain_id=domain), 0)
                    self.assertIsNone(read_latest_metadata("topic", "data", domain_id=domain))
            finally:
                reg.close()
