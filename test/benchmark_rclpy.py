"""Compare public rclpy APIs. Run each implementation in a fresh process."""
import argparse
import json
import os
import resource
import sys
import time


def memory_kib():
    if sys.platform.startswith("linux"):
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=5000)
    parser.add_argument("--warmup", type=int, default=300)
    parser.add_argument("--expect", choices=("rclpy", "lwrclpy"), required=True)
    args = parser.parse_args()
    if args.count < 1 or args.warmup < 0:
        parser.error("count must be positive and warmup nonnegative")

    started = time.perf_counter_ns()
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
    from std_msgs.msg import Int32

    implementation = "lwrclpy" if "lwrclpy" in sys.modules else "rclpy"
    if implementation != args.expect:
        parser.error(f"expected {args.expect}, loaded {implementation} via {rclpy.__file__}")

    rclpy.init(args=[])
    executor = SingleThreadedExecutor()
    node = rclpy.create_node("latency_bench")
    try:
        executor.add_node(node)
        received = None
        arrival = 0

        def callback(msg):
            nonlocal received, arrival
            arrival = time.perf_counter_ns()
            received = int(msg.data)

        topic = f"/bench_{os.getpid()}/latency"
        sub = node.create_subscription(Int32, topic, callback, 10)
        pub = node.create_publisher(Int32, topic, 10)
        setup_ms = (time.perf_counter_ns() - started) / 1e6
        deadline = time.monotonic() + 10
        while not (pub.get_subscription_count() and sub.get_publisher_count()):
            if time.monotonic() >= deadline:
                raise TimeoutError("DDS endpoints did not match")
            executor.spin_once(timeout_sec=0.01)

        def exchange(i):
            nonlocal received
            received = None
            msg = Int32(data=i)
            start = time.perf_counter_ns()
            pub.publish(msg)
            while received is None:
                executor.spin_once(timeout_sec=1.0)
                if time.perf_counter_ns() - start > 2_000_000_000:
                    raise TimeoutError(f"missing sample {i}")
            if received != i:
                raise ValueError(f"expected {i}, received {received}")
            return arrival - start

        for i in range(-args.warmup, 0):
            exchange(i)
        rss = memory_kib()
        cpu_start = time.process_time_ns()
        times = [exchange(i) for i in range(args.count)]
        cpu = (time.process_time_ns() - cpu_start) / args.count / 1000
        times.sort()
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":
            peak /= 1024
        print(json.dumps(dict(
            implementation=implementation, module=rclpy.__file__, count=args.count,
            setup_ms=round(setup_ms, 2), rss_kib=rss, peak_kib=round(peak),
            cpu_us=round(cpu, 2),
            **{f"p{p}_us": round(times[(p * args.count - 1) // 100] / 1000, 2)
               for p in (50, 95, 99)},
        )), flush=True)
    finally:
        executor.shutdown()
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
