"""Measure matched, same-process Fast DDS round trips with payload checks."""
import argparse
import os
import statistics
import time

import rclpy
from lwrclpy.shared_memory import get_shared_memory_buffer
from std_msgs.msg import Int32, UInt8MultiArray


def measure(node, mode, count, trials, size):
    scalar = mode == "int32"
    cls = Int32 if scalar else UInt8MultiArray
    topic = f"/bench_{os.getpid()}/{mode}"
    sub = node.create_subscription(cls, topic, None, 10)
    pub = node.create_publisher(cls, topic, 10)
    deadline = time.monotonic() + 5
    while not (pub.get_subscription_count() and sub.get_publisher_count()):
        if time.monotonic() >= deadline:
            raise TimeoutError("DDS endpoints did not match")
        time.sleep(0.01)

    # Prepare the payloads before timing. Alternate values to detect stale samples.
    payloads = [bytes([i]) * size for i in range(4)] if not scalar else range(4)
    messages = [cls(data=data) for data in payloads]

    def exchange(index):
        data, msg = payloads[index], messages[index]
        if scalar:
            pub.publish(msg)
        elif not pub.publish_shared_memory(msg, data, publish_ros_payload=mode == "dual"):
            raise RuntimeError("Shared memory export failed")
        sample = sub.take_one()
        if sample is None:
            deadline = time.monotonic() + 3
            while sample is None:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Sample did not arrive")
                time.sleep(0.0001)
                sample = sub.take_one()
        received = sample[0]
        if scalar:
            valid = int(received.data) == data
        else:
            buf = get_shared_memory_buffer(received)
            valid = buf is not None and buf.nbytes == size
            if valid:
                with buf.open_memoryview() as view:
                    valid = view[0] == data[0] and view[-1] == data[-1]
        if not valid:
            raise ValueError(f"Incorrect payload or transport for {mode}")

    for i in range(12):
        exchange(i % 4)
    wall, cpu = [], []
    for _ in range(trials):
        start = time.perf_counter_ns()
        start_cpu = time.thread_time_ns()
        for i in range(count):
            exchange(i % 4)
        cpu.append((time.thread_time_ns() - start_cpu) / count / 1000)
        wall.append((time.perf_counter_ns() - start) / count / 1000)
    print(f"{mode:8}  wall {statistics.median(wall):9.2f} us  "
          f"thread CPU {statistics.median(cpu):9.2f} us  ({trials} x {count})", flush=True)
    node.destroy_subscription(sub)
    node.destroy_publisher(pub)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=7)
    parser.add_argument("--size", type=int, default=512 * 1024, help="payload bytes")
    args = parser.parse_args()
    if args.trials < 1 or args.size < 1:
        parser.error("trials and size must be positive")
    rclpy.init()
    try:
        node = rclpy.create_node("bench_pubsub")
        for mode in ("int32", "signal", "dual"):
            measure(node, mode, 1000 if mode == "int32" else 32, args.trials, args.size)
    finally:
        rclpy.shutdown()


if __name__ == "__main__":
    main()
