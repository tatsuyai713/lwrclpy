"""Callback delivery and overflow accounting under concurrent load."""

import threading
import unittest

from lwrclpy._callback_queue import CallbackQueue


class CallbackQueueTests(unittest.TestCase):
    def test_burst_keeps_fifo_order_for_retained_items(self):
        for policy, retained in (("drop_newest", [0, 1, 2]), ("drop_oldest", [7, 8, 9])):
            with self.subTest(policy=policy):
                queue = CallbackQueue(maxsize=3, drop_policy=policy)
                entered, release, done = (threading.Event() for _ in range(3))
                values = []

                def block():
                    entered.set()
                    release.wait(5)

                def receive(value):
                    values.append(value)
                    if len(values) == 3:
                        done.set()

                try:
                    queue.enqueue(block, None)
                    self.assertTrue(entered.wait(2))
                    for i in range(10):
                        queue.enqueue(receive, i)
                    release.set()
                    self.assertTrue(done.wait(2))
                    self.assertEqual(values, retained)
                    self.assertEqual(queue.drop_count, 7)
                finally:
                    release.set()
                    queue.close()

    def test_concurrent_enqueue_delivers_or_drops_exactly_once(self):
        queue = CallbackQueue(maxsize=8)
        received, dropped = [], []
        drained = threading.Event()
        self.addCleanup(queue.close)

        def produce(offset):
            for index in range(offset, offset + 500):
                def receive(index=index):
                    received.append(index)

                receive._lwrclpy_on_dropped = lambda index=index: dropped.append(index)
                queue.enqueue(receive, None)

        workers = [threading.Thread(target=produce, args=(n * 500,)) for n in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(3)
            self.assertFalse(worker.is_alive())
        queue.enqueue(drained.set, None)
        self.assertTrue(drained.wait(2))
        self.assertEqual(sorted(received + dropped), list(range(2000)))
        self.assertEqual(len(dropped), queue.drop_count)
