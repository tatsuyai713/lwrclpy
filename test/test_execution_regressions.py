"""Scheduling and timer tests independent of DDS discovery."""

import asyncio
import queue
import threading
import unittest
from unittest.mock import patch

from lwrclpy.context import get_default_context
from lwrclpy.executors import MultiThreadedExecutor, SingleThreadedExecutor, spin_once
from lwrclpy.future import Future
from lwrclpy.timer import create_timer


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        context = get_default_context()
        context.init()
        self.addCleanup(context.try_shutdown)
        self.executor = SingleThreadedExecutor()
        self.addCleanup(self.executor.shutdown)

    def test_work_submitted_during_wait(self):
        scanned = threading.Event()

        class IdleNode:
            def _pop_callback(self):
                scanned.set()

        self.executor.add_node(IdleNode())
        thread = threading.Thread(target=self.executor.spin_once, args=(0.5,))
        thread.start()
        self.assertTrue(scanned.wait(1))
        task = self.executor.create_task(lambda: 17)
        thread.join(1)
        self.assertEqual(task.result(), 17)

    def test_spin_once_preserves_membership(self):
        class Node:
            pass

        node = Node()
        self.assertTrue(self.executor.add_node(node))
        self.assertFalse(self.executor.add_node(node))
        task = self.executor.create_task(lambda: 23)
        spin_once(node, executor=self.executor, timeout_sec=0)
        self.assertEqual(task.result(), 23)
        self.assertEqual(self.executor.get_nodes(), [node])

    def test_spin_until_future_complete(self):
        task = self.executor.create_task(lambda: 42)
        self.executor.spin_until_future_complete(task, timeout_sec=0)
        self.assertEqual(task.result(), 42)
        future = Future()
        self.executor.spin_until_future_complete(future, timeout_sec=0)
        self.assertFalse(future._callbacks)

    def test_single_work_items_do_not_wake_every_worker(self):
        from lwrclpy.node import Node

        node = Node("wakeup_test")
        self.addCleanup(node.destroy_node)
        self.executor.add_node(node)
        guard = node.create_guard_condition(lambda: None)
        condition = self.executor._wake_event._condition
        with patch.object(condition, "notify_all", wraps=condition.notify_all) as broadcast:
            guard.trigger()
            self.executor.create_task(lambda: 42)
            broadcast.assert_not_called()
            self.executor.wake()
            self.executor.remove_node(node)
            self.executor.shutdown()
            self.assertEqual(broadcast.call_count, 3)

    def test_filtered_waiter_cannot_consume_the_only_notification(self):
        from lwrclpy.node import Node

        node = Node("filtered_wakeup")
        self.addCleanup(node.destroy_node)
        self.executor.add_node(node)
        guard = node.create_guard_condition(lambda: None)
        condition = self.executor._wake_event._condition
        stop = threading.Event()

        def while_waiting(timeout):
            guard.trigger()
            stop.set()

        with patch.object(condition, "notify_all", wraps=condition.notify_all) as broadcast:
            with patch.object(condition, "wait", side_effect=while_waiting):
                with self.assertRaises(StopIteration):
                    self.executor.wait_for_ready_callbacks(nodes=[], condition=stop.is_set)
            broadcast.assert_called_once()
            self.executor.create_task(lambda: None)
            broadcast.assert_called_once()

    def test_each_new_task_can_wake_a_different_worker(self):
        executor = MultiThreadedExecutor(num_threads=3)
        thread = threading.Thread(target=executor.spin)
        thread.start()
        barrier = threading.Barrier(3, timeout=2)
        try:
            tasks = [executor.create_task(barrier.wait) for _ in range(3)]
            self.assertEqual(sorted(task.result(timeout=3) for task in tasks), [0, 1, 2])
        finally:
            executor.shutdown()
            thread.join(1)
        self.assertFalse(thread.is_alive())

    def test_worker_can_initiate_shutdown(self):
        executor = MultiThreadedExecutor(num_threads=1)
        task = executor.create_task(executor.shutdown)
        thread = threading.Thread(target=executor.spin)
        thread.start()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(task.exception(timeout=1))

    def test_cancelled_waiter_releases_future_callback(self):
        async def run():
            future = Future()
            waiter = asyncio.ensure_future(future)
            await asyncio.sleep(0)
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            self.assertFalse(future._callbacks)

        asyncio.run(run())


class TimerTests(unittest.TestCase):
    def test_destroyed_timer_cannot_restart(self):
        timer = create_timer(60, lambda: None)
        self.addCleanup(timer.cancel)
        timer.cancel()
        timer.reset()
        timer.destroy()
        self.assertTrue(timer.is_canceled())
        with self.assertRaises(RuntimeError):
            timer.reset()

    def test_reset_invalidates_pending_calls(self):
        callbacks = queue.Queue()
        calls = []
        timer = create_timer(0.01, lambda: calls.append(1), enqueue_cb=callbacks.put)
        self.addCleanup(timer.cancel)
        stale = callbacks.get(timeout=1)
        self.assertTrue(timer.is_ready())
        timer.reset()
        stale()
        self.assertFalse(calls)
        callbacks.get(timeout=1)()
        self.assertEqual(calls, [1])

    def test_period_extension_postpones_queued_callback(self):
        callbacks = queue.Queue()
        timer = create_timer(0.01, lambda: None, enqueue_cb=callbacks.put)
        self.addCleanup(timer.cancel)
        queued = callbacks.get(timeout=1)
        timer.timer_period_ns = 60_000_000_000
        self.assertFalse(timer.is_ready())
        queued()
        self.assertEqual(timer.call_count, 0)
        timer.timer_period_ns = 10_000_000
        callbacks.get(timeout=1)()
        self.assertEqual(timer.call_count, 1)

    def test_period_change_and_autostart(self):
        fired = threading.Event()
        timer = create_timer(60, fired.set, autostart=False)
        self.addCleanup(timer.cancel)
        self.assertTrue(timer.is_canceled())
        self.assertIsNone(timer.time_until_next_call())
        timer.reset()
        self.assertGreater(timer.time_until_next_call(), 1_000_000_000)
        timer.timer_period_ns = 10_000_000
        self.assertTrue(fired.wait(1))
        self.assertIsInstance(timer.time_since_last_call(), int)

    def test_drop_releases_pending_timer(self):
        callbacks = queue.Queue()
        timer = create_timer(0.01, lambda: None, enqueue_cb=callbacks.put)
        self.addCleanup(timer.cancel)
        callbacks.get(timeout=1)._lwrclpy_on_dropped()
        callbacks.get(timeout=1)()
        self.assertEqual(timer.call_count, 1)

    def test_async_timer_callback(self):
        fired = threading.Event()

        async def callback():
            fired.set()

        timer = create_timer(0.01, callback, oneshot=True)
        self.addCleanup(timer.cancel)
        self.assertTrue(fired.wait(1))


class CallbackQueueTests(unittest.TestCase):
    def test_bounded_queue_invokes_drop_hooks(self):
        from lwrclpy._callback_queue import CallbackQueue

        for policy, expected in (("drop_oldest", 1), ("drop_newest", 2)):
            with self.subTest(policy=policy):
                queue_ = CallbackQueue(maxsize=1, drop_policy=policy)
                entered, release = threading.Event(), threading.Event()
                dropped = []

                def block():
                    entered.set()
                    release.wait(2)

                def first():
                    pass

                def second():
                    pass

                first._lwrclpy_on_dropped = lambda: dropped.append(1)
                second._lwrclpy_on_dropped = lambda: dropped.append(2)
                try:
                    queue_.enqueue(block, None)
                    self.assertTrue(entered.wait(1))
                    queue_.enqueue(first, None)
                    queue_.enqueue(second, None)
                    self.assertEqual(dropped, [expected])
                    self.assertEqual(queue_.drop_count, 1)
                finally:
                    release.set()
                    queue_.close()
