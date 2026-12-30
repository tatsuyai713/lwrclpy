"""Check that queued DDS samples retain their own shared-memory payloads."""
import os
import tempfile
import time
import unittest
from unittest.mock import patch

import rclpy
from rclpy.context import Context
from std_msgs.msg import UInt8MultiArray

from lwrclpy.shared_memory import get_shared_memory_buffer


class SharedMemoryBurstTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.context = Context()
        cls.context.init(domain_id=52)
        cls.addClassCleanup(cls.context.try_shutdown)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = patch("tempfile.gettempdir", return_value=temp.name)
        directory.start()
        self.addCleanup(directory.stop)
        settings = patch.dict(os.environ, LWRCLPY_AUTO_SHM_THRESHOLD="4",
                              LWRCLPY_AUTO_SHM_FIELDS="data", LWRCLPY_SHM_KEEPALIVE="16")
        settings.start()
        self.addCleanup(settings.stop)
        self.node = rclpy.create_node("shm_burst", context=self.context)
        self.addCleanup(self.node.destroy_node)
        topic = f"/shm_{os.getpid()}_{self._testMethodName}"
        self.received = []
        self.sub = self.node.create_subscription(UInt8MultiArray, topic, self.received.append, 10)
        self.pub = self.node.create_publisher(UInt8MultiArray, topic, 10)
        deadline = time.monotonic() + 3
        while self.pub.get_subscription_count() == 0 or self.sub.get_publisher_count() == 0:
            if time.monotonic() >= deadline:
                self.fail("DDS endpoints did not match")
            time.sleep(0.01)

    def receive(self, count, *, polling):
        deadline = time.monotonic() + 3
        while len(self.received) < count and time.monotonic() < deadline:
            if polling:
                sample = self.sub.take_one()
                if sample is None:
                    time.sleep(0.01)
                else:
                    self.received.append(sample[0])
            else:
                rclpy.spin_once(self.node, timeout_sec=0.05)
        self.assertEqual(len(self.received), count)

    def test_plain_empty_payload_is_not_a_signal(self):
        payload = b"payload"
        self.assertTrue(self.pub.publish_shared_memory(
            UInt8MultiArray(data=payload), payload, publish_ros_payload=False))
        self.pub.publish(UInt8MultiArray())
        self.receive(2, polling=True)
        self.assertEqual([bytes(msg.data) for msg in self.received], [payload, b""])
        self.assertIsNone(get_shared_memory_buffer(self.received[1]))

    def check_burst(self, *, polling, automatic=False):
        # Equal lengths make matching by size alone insufficient. Queue every
        # sample before spinning or polling so that the latest record changes.
        payloads = [f"sample-{index}".encode() for index in range(5)]
        for payload in payloads:
            msg = UInt8MultiArray(data=payload)
            if automatic:
                self.pub.publish(msg)
            else:
                self.assertTrue(self.pub.publish_shared_memory(msg, payload, publish_ros_payload=False))

        self.receive(len(payloads), polling=polling)
        self.assertEqual([bytes(msg.data) for msg in self.received], payloads)
        for msg, expected in zip(self.received, payloads):
            buffer = get_shared_memory_buffer(msg)
            self.assertIsNotNone(buffer)
            self.assertEqual(buffer.tobytes(), expected)

    def test_failed_write_preserves_previous_signal(self):
        self.pub._shm_keepalive_limit = 1
        self.assertTrue(self.pub.publish_shared_memory(
            UInt8MultiArray(), b"first", publish_ros_payload=False))
        with patch.object(self.pub, "_writer") as writer:
            writer.write.return_value = False
            with self.assertRaises(RuntimeError):
                self.pub.publish_shared_memory(UInt8MultiArray(), b"later", publish_ros_payload=False)
        self.receive(1, polling=True)
        self.assertEqual(bytes(self.received[0].data), b"first")

    def test_expired_signal_never_uses_a_newer_allocation(self):
        self.pub._shm_keepalive_limit = 1
        for payload in (b"first", b"later"):
            self.assertTrue(self.pub.publish_shared_memory(
                UInt8MultiArray(data=payload), payload, publish_ros_payload=False))
        self.receive(2, polling=True)
        self.assertIsNone(get_shared_memory_buffer(self.received[0]))
        self.assertEqual([bytes(msg.data) for msg in self.received], [b"", b"later"])

    def test_signal_burst_polling(self):
        self.check_burst(polling=True)

    def test_signal_burst_callback(self):
        self.check_burst(polling=False)

    def test_automatic_burst_polling(self):
        self.check_burst(polling=True, automatic=True)
