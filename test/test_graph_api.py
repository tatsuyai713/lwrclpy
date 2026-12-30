import unittest

import rclpy
from rclpy.topic_endpoint_info import TopicEndpointTypeEnum
from std_msgs.msg import String


class GraphApiTest(unittest.TestCase):
    def setUp(self):
        rclpy.init()
        self.addCleanup(rclpy.try_shutdown)

    def test_destroy_subscription_in_own_callback(self):
        import time
        from std_msgs.msg import Int32

        node = rclpy.create_node("release_reader")
        self.addCleanup(node.destroy_node)
        seen = []

        def on_value(msg):
            seen.append(int(msg.data))
            node.destroy_subscription(sub)

        async def on_async_value(msg):
            on_value(msg)

        for callback in (on_value, on_async_value):
            seen.clear()
            topic = callback.__name__
            sub = node.create_subscription(Int32, topic, callback, 10)
            pub = node.create_publisher(Int32, topic, 10)
            deadline = time.monotonic() + 5
            while not pub.get_subscription_count() and time.monotonic() < deadline:
                time.sleep(0.01)
            pub.publish(Int32(data=17))
            while not seen and time.monotonic() < deadline:
                rclpy.spin_once(node, timeout_sec=0.1)
            self.assertEqual(seen, [17])
            self.assertIsNone(sub._reader)
            self.assertEqual(sub._active_loans, 0)

    def test_scalar_topics_skip_buffer_endpoints(self):
        from std_msgs.msg import Int32, UInt8MultiArray

        node = rclpy.create_node("scalar_topics")
        self.addCleanup(node.destroy_node)
        for cls in (String, Int32, UInt8MultiArray):
            topic = "/" + cls.__name__.lower()
            pub = node.create_publisher(cls, topic, 10)
            sub = node.create_subscription(cls, topic, lambda msg: None, 10)
            buffers = cls is UInt8MultiArray
            self.assertEqual(pub._shm_metadata_pub is not None, buffers)
            self.assertEqual(pub._cuda_ipc_metadata_pub is not None, buffers)
            self.assertEqual(sub in node._metadata_subscriptions, buffers)
            self.assertTrue(node.destroy_publisher(pub))
            self.assertTrue(node.destroy_subscription(sub))
            self.assertFalse(node._metadata_subscriptions)

    def test_metadata_cleanup_and_ros_rt_namespace(self):
        node = rclpy.create_node(node_name="graph_cleanup")
        self.addCleanup(node.destroy_node)
        first = node.create_publisher(String, "/rt/data", 10)
        second = node.create_publisher(String, "/rt/data", 10)
        sub = node.create_subscription(String, "/rt/data", lambda msg: None, 10)
        self.assertEqual(first.topic_name, "/rt/data")
        self.assertEqual(sub.get_topic_name(), "rt/rt/data")
        self.assertTrue(node.destroy_publisher(first))
        self.assertFalse(node.destroy_publisher(first))
        self.assertEqual(node.count_publishers("/rt/data"), 1)
        self.assertTrue(node.destroy_subscription(sub))
        self.assertTrue(node.destroy_publisher(second))
        self.assertEqual(node.get_topic_names_and_types(), [])

    def test_service_response_runs_through_executor(self):
        from std_srvs.srv import SetBool

        def echo(request, response):
            response.success = True
            response.message = str(request.data)
            return response

        node = rclpy.create_node("service_roundtrip")
        try:
            node.create_service(SetBool, "test_echo_bool", echo)
            client = node.create_client(SetBool, "test_echo_bool")
            self.assertTrue(client.wait_for_service(timeout_sec=5))
            for flag in (True, False):
                request = SetBool.Request()
                request.data = flag
                future = client.call_async(request)
                rclpy.spin_until_future_complete(node, future, timeout_sec=5)
                self.assertTrue(future.done())
                self.assertEqual(str(future.result().message), str(flag))
            self.assertTrue(node.destroy_client(client))
            self.assertFalse(client.wait_for_service(timeout_sec=0.1))
        finally:
            node.destroy_node()

    def test_local_topic_endpoint_info(self):
        node = rclpy.create_node("graph_api_test")
        try:
            node.create_publisher(String, "chatter", 10)
            node.create_subscription(String, "/chatter", lambda msg: None, 10)

            publishers = node.get_publishers_info_by_topic("chatter")
            subscriptions = node.get_subscriptions_info_by_topic("/chatter")

            self.assertEqual(1, len(publishers))
            self.assertEqual(1, len(subscriptions))
            self.assertEqual(TopicEndpointTypeEnum.PUBLISHER, publishers[0].endpoint_type)
            self.assertEqual(TopicEndpointTypeEnum.SUBSCRIPTION, subscriptions[0].endpoint_type)
            self.assertEqual("graph_api_test", publishers[0].node_name)
            self.assertEqual("/", publishers[0].node_namespace)
            self.assertEqual("std_msgs/msg/String", publishers[0].topic_type)
            self.assertEqual("std_msgs/msg/String", subscriptions[0].topic_type)
            self.assertEqual(1, node.count_publishers("chatter"))
            self.assertEqual(1, node.count_subscribers("/chatter"))
            self.assertIn(("/chatter", ["std_msgs/msg/String"]), node.get_topic_names_and_types())
            self.assertIn(("rt/chatter", ["std_msgs/msg/String"]), node.get_topic_names_and_types(no_demangle=True))
            self.assertIn(
                ("/chatter", ["std_msgs/msg/String"]),
                node.get_publisher_names_and_types_by_node("graph_api_test", "/"),
            )
        finally:
            node.destroy_node()
            rclpy.shutdown()


if __name__ == "__main__":
    unittest.main()
