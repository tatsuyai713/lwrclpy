#!/usr/bin/env python3
"""Minimal service client using std_srvs/srv/SetBool."""
import time

import rclpy
from std_srvs.srv import SetBool


def main():
    rclpy.init()
    node = rclpy.create_node("set_bool_client")
    try:
        client = node.create_client(SetBool, "set_flag")
        if not client.wait_for_service(timeout_sec=10.0):
            raise TimeoutError("SetBool service unavailable")
        for i in range(5):
            req = SetBool.Request()
            req.data = (i % 2) == 0
            node.get_logger().info(f"request {i}: data={req.data}")
            future = client.call_async(req)
            rclpy.spin_until_future_complete(node, future, timeout_sec=5.0)
            if not future.done():
                raise TimeoutError(f"No response to request {i}")
            resp = future.result()
            node.get_logger().info(f"response {i}: success={resp.success} msg={resp.message}")
            time.sleep(0.5)
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
