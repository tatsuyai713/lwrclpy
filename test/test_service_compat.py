"""Service lifecycle and Fast DDS request/reply correlation tests."""
import asyncio
import os
import unittest
from unittest.mock import patch

import rclpy
from rclpy.client import Client
from rclpy.context import Context
from rclpy.service import Service
from std_srvs.srv import SetBool


def request(flag):
    msg = SetBool.Request()
    msg.data = flag
    return msg


def echo(req, response):
    response.success = bool(req.data)
    return response


class ServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.context = Context()
        cls.context.init()
        cls.addClassCleanup(cls.context.try_shutdown)

    def setUp(self):
        self.name = f"/svc_{os.getpid()}_{self._testMethodName}"
        self.node = rclpy.create_node("test_service", context=self.context)
        self.addCleanup(self.node.destroy_node)
        self.client = self.node.create_client(SetBool, self.name)

    def start(self, callback=echo):
        service = self.node.create_service(SetBool, self.name, callback)
        self.assertTrue(self.client.wait_for_service(timeout_sec=3))
        return service

    def result(self, future):
        rclpy.spin_until_future_complete(self.node, future, timeout_sec=3)
        self.assertTrue(future.done())
        return future.result()

    def test_async_callback_and_client_identity(self):
        async def handle(req, res):
            await asyncio.sleep(0)
            return echo(req, res)

        service = self.start(handle)
        self.assertIsInstance(self.client, Client)
        self.assertIsInstance(service, Service)
        self.assertEqual(service.service_name, self.name)
        self.assertIs(self.client.srv_type, SetBool)
        other = self.node.create_client(SetBool, self.name)
        self.assertTrue(other.wait_for_service(timeout_sec=3))
        first = self.client.call_async(request(True))
        second = other.call_async(request(False))
        self.assertTrue(self.result(first).success)
        self.assertFalse(self.result(second).success)

    def test_cancel_and_late_reply(self):
        self.start()
        old = self.client.call_async(request(True))
        self.assertTrue(old.cancel())
        self.assertFalse(self.client._pending)
        first = self.client.call_async(request(False))
        second = self.client.call_async(request(True))
        self.assertFalse(self.result(first).success)
        self.assertTrue(self.result(second).success)

    def test_legacy_server_without_identity(self):
        service = self.start()

        def legacy_reply(msg, related):
            service._response_pub.publish(msg)

        with patch.object(service._response_pub, "publish_sample", legacy_reply):
            self.assertTrue(self.result(self.client.call_async(request(True))).success)
            second = self.client.call_async(request(False))
            with self.assertRaises(RuntimeError):
                self.client.call_async(request(True))
            self.assertFalse(self.result(second).success)

    def test_cancelled_legacy_reply_cannot_complete_next_request(self):
        service = self.start()

        def legacy_reply(msg, related):
            service._response_pub.publish(msg)

        with patch.object(service._response_pub, "publish_sample", legacy_reply):
            old = self.client.call_async(request(True))
            self.assertTrue(old.cancel())
            new = self.client.call_async(request(False))
            with self.assertRaisesRegex(RuntimeError, "untagged"):
                self.result(new)

    def test_two_clients_cannot_claim_an_untagged_reply(self):
        service = self.start()
        other = self.node.create_client(SetBool, self.name)
        self.assertTrue(other.wait_for_service(timeout_sec=3))

        def legacy_reply(msg, related):
            service._response_pub.publish(msg)

        with patch.object(service._response_pub, "publish_sample", legacy_reply):
            first = self.client.call_async(request(True))
            second = other.call_async(request(False))
            for future in (first, second):
                with self.assertRaisesRegex(RuntimeError, "untagged"):
                    self.result(future)

    def test_queued_legacy_reply_survives_peer_destruction(self):
        service = self.start()
        other = self.node.create_client(SetBool, self.name)
        self.assertTrue(other.wait_for_service(timeout_sec=3))
        sent = []

        def legacy_reply(msg, related):
            service._response_pub.publish(msg)
            sent.append(True)

        with patch.object(service._response_pub, "publish_sample", legacy_reply):
            self.client.call_async(request(True))
            for _ in range(10):
                if sent:
                    break
                rclpy.spin_once(self.node, timeout_sec=0.2)
            self.assertTrue(sent)
            new = other.call_async(request(False))
            self.assertTrue(self.node.destroy_client(self.client))
            with self.assertRaisesRegex(RuntimeError, "untagged"):
                self.result(new)

    def test_unrelated_legacy_clients_do_not_interfere(self):
        service = self.start()
        other = self.node.create_client(SetBool, self.name)
        other.destroy()
        self.node.create_client(SetBool, self.name + "_other")
        distinct_context = Context()
        distinct_context.init(domain_id=(self.context.get_domain_id() + 1) % 100)
        self.addCleanup(distinct_context.try_shutdown)
        distinct_node = rclpy.create_node("other_domain", context=distinct_context)
        self.addCleanup(distinct_node.destroy_node)
        distinct_node.create_client(SetBool, self.name)

        def legacy_reply(msg, related):
            service._response_pub.publish(msg)

        with patch.object(service._response_pub, "publish_sample", legacy_reply):
            self.assertTrue(self.result(self.client.call_async(request(True))).success)

    def test_legacy_client_without_write_params(self):
        self.start()
        with patch.object(self.client._publisher, "publish_sample", self.client._publisher.publish):
            self.assertTrue(self.result(self.client.call_async(request(True))).success)

    def test_ambiguous_legacy_replies_are_not_guessed(self):
        service = self.start()

        def legacy_reply(msg, related):
            service._response_pub.publish(msg)

        with patch.object(service._response_pub, "publish_sample", legacy_reply):
            first = self.client.call_async(request(True))
            second = self.client.call_async(request(False))
            for future in (first, second):
                with self.assertRaises(RuntimeError):
                    self.result(future)

    def test_validation_and_failed_callbacks(self):
        service = self.start()
        with self.assertRaises(TypeError):
            self.client.call_async(SetBool.Response())
        with self.assertRaises(TypeError):
            self.client.call(object(), timeout_sec=0)
        with patch.object(service._response_pub, "publish_sample") as send:
            service.callback = lambda req, res: object()
            with self.assertRaises(TypeError):
                service._on_request(request(False), None)
            service.callback = lambda req, res: 1 / 0
            with self.assertRaises(ZeroDivisionError):
                service._on_request(request(True), None)
            send.assert_not_called()

    def test_timeout_and_destroy(self):
        with self.assertRaises(TimeoutError):
            self.client.call(request(True), timeout_sec=0)
        self.assertFalse(self.client._pending)
        pending = self.client.call_async(request(False))
        self.client.destroy()
        self.assertTrue(pending.cancelled())
        self.assertFalse(self.client.wait_for_service(timeout_sec=0))
        self.assertTrue(self.context.ok())

    def test_remove_pending(self):
        future = self.client.call_async(request(False))
        seq = next(iter(self.client._pending))
        self.assertIs(future, self.client.get_pending_request(seq))
        self.client.remove_pending_request(future)
        self.assertFalse(future.done())
        with self.assertRaises(KeyError):
            self.client.get_pending_request(seq)
        future.cancel()
