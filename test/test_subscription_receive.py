"""Ownership and filtering on the copied DDS receive path."""
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from lwrclpy.subscription import Subscription, _ReaderListener
import fastdds


class Reader:
    def __init__(self, *events):
        self.events = iter(events)
        self.outputs = []

    def take_next_sample(self, data, info):
        self.outputs.append((data, info))
        event = next(self.events)
        if event is None:
            return fastdds.RETCODE_NO_DATA
        if isinstance(event, Exception):
            raise event
        info.valid_data = event >= 0
        info.publication_sequence_number = event
        data.value = event
        return fastdds.RETCODE_OK


@patch("lwrclpy.subscription.fastdds.SampleInfo", SimpleNamespace)
class ReceiveTests(unittest.TestCase):
    def make_subscription(self, *events, callback=None, predicate=None):
        sub = Subscription.__new__(Subscription)
        sub._reader_lock = threading.Lock()
        sub._reader = Reader(*events)
        sub._destroyed = False
        sub._take_count = 0
        sub._listener = _ReaderListener(
            None, callback, SimpleNamespace, expose_fields=False,
            content_filter_predicate=predicate,
        )
        return sub

    def test_only_unpublished_outputs_are_reused(self):
        sub = self.make_subscription(None, None, 1, 2)
        self.assertIsNone(sub.take_one())
        self.assertEqual(sub.take(1), [])
        first, first_info = sub.take_one()
        (second, second_info), = sub.take(1)
        for before, during, after in zip(*sub._reader.outputs[:3]):
            self.assertIs(before, during)
            self.assertIs(during, after)
        self.assertIsNot(first, second)
        self.assertEqual((first.value, second.value), (1, 2))
        self.assertEqual(first_info.publication_sequence_number, 1)
        self.assertEqual(second_info.publication_sequence_number, 2)

    def test_failed_take_discards_outputs(self):
        sub = self.make_subscription(None, RuntimeError("read error"), 3)
        self.assertIsNone(sub.take_one())
        self.assertIsNone(sub.take_one())
        self.assertEqual(sub.take_one()[0].value, 3)
        for failed, delivered in zip(*sub._reader.outputs[1:]):
            self.assertIsNot(failed, delivered)

    def test_callback_without_metadata_can_reuse_info(self):
        sub = self.make_subscription(1, 2, 3, callback=lambda msg: None)
        items, full = sub._listener._read_many_from_reader(sub._reader, 2)
        self.assertTrue(full)
        self.assertEqual([(msg.value, info) for msg, info in items], [(1, None), (2, None)])
        self.assertIs(sub._reader.outputs[0][1], sub._reader.outputs[1][1])
        self.assertEqual(sub.take_one()[1].publication_sequence_number, 3)

    def test_callbacks_retaining_metadata_see_independent_samples(self):
        sub = self.make_subscription(1, 2, callback=lambda msg, info: None)
        items, _ = sub._listener._read_many_from_reader(sub._reader, 2)
        self.assertEqual([info.publication_sequence_number for _, info in items], [1, 2])

    def test_direct_take_retains_filter_and_counter_semantics(self):
        sub = self.make_subscription(-1, 1, 2, 3, 4, predicate=lambda m: m.value % 2 == 0)
        self.assertIsNone(sub.take_one())
        self.assertIsNone(sub.take_one())
        self.assertEqual(sub.take_one()[0].value, 2)
        self.assertEqual([m.value for m, _ in sub.take(2)], [4])
        self.assertEqual(sub._take_count, 2)
        sub._destroyed = True
        self.assertIsNone(sub.take_one())

    def test_single_callback_runs_in_drain_without_reader_lock(self):
        callbacks = []
        seen = []

        def receive(msg, info):
            self.assertFalse(sub._reader_lock.locked())
            self.assertFalse(listener._callback_pending)
            seen.append((msg.value, info.publication_sequence_number))

        sub = self.make_subscription(1, None, 2, None, callback=receive)
        listener = sub._listener
        listener._reader_lock = sub._reader_lock
        listener._enqueue_cb = lambda cb, _: callbacks.append(cb)
        for i in (1, 2):
            listener.on_data_available(sub._reader)
            self.assertEqual(len(callbacks), 1)
            callbacks.pop()()
            self.assertEqual(callbacks, [])
            self.assertEqual(seen[-1], (i, i))

    def test_single_loan_returned_after_user_exception(self):
        def fail(msg):
            raise ValueError("test failure")

        listener = self.make_subscription(callback=fail)._listener
        listener._auto_loan_receive = True
        loan = Mock()
        with patch.object(listener, "_loaned_take_one_from_reader",
                          side_effect=[(object(), None, loan), None]):
            with self.assertRaisesRegex(ValueError, "test failure"):
                listener._drain_reader_callbacks(None)
        loan.return_loan.assert_called_once_with()
        self.assertFalse(listener._callback_pending)
