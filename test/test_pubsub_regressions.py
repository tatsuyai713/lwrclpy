"""Reader draining, callback dispatch, and publisher lifetime regressions."""
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from lwrclpy.message_utils import _assign, _get_value
from lwrclpy.publisher import Publisher, _LoanedMessage
from lwrclpy.subscription import Subscription, _ReaderListener


class Reader:
    def __init__(self, *values):
        self.values = iter(values)

    def take_next_sample(self, data, info):
        value = next(self.values, None)
        if value is None:
            return False
        info.valid_data = value >= 0
        data.value = value
        return True


class PubSubTests(unittest.TestCase):
    def setUp(self):
        self.queue = []
        self.received = []

    def test_large_payload_checks_every_chunk(self):
        from lwrclpy.shared_memory import _same_payload

        expected = memoryview(bytes(2 * 65536 + 3))
        actual = memoryview(bytearray(expected))
        self.assertTrue(_same_payload(expected, actual))
        self.assertFalse(_same_payload(expected, actual[:-1]))
        for index in (0, 65535, 65536, 100000, -1):
            actual[index] = 1
            self.assertFalse(_same_payload(expected, actual))
            actual[index] = 0

    def test_stale_shared_memory_cannot_replace_dds_data(self):
        from lwrclpy.shared_memory import export_shared_memory_metadata, get_shared_memory_buffer

        allocation = export_shared_memory_metadata(b"old!", topic="rt/test")
        self.addCleanup(allocation.close)
        sub = Subscription.__new__(Subscription)
        sub._shm_topic_name = ""
        sub._shm_latest_by_field = {"data": allocation.metadata}
        msg = SimpleNamespace(data=b"new!")
        sub._attach_latest_shared_memory(msg)
        self.assertEqual(msg.data, b"new!")
        self.assertIsNone(get_shared_memory_buffer(msg))
        for payload in (b"old!", b""):
            msg = SimpleNamespace(data=payload)
            sub._attach_latest_shared_memory(msg)
            self.assertEqual(bytes(msg.data), b"old!")
            get_shared_memory_buffer(msg).close()
        allocation.close()
        msg = SimpleNamespace(data=b"")
        sub._attach_latest_shared_memory(msg)
        self.assertIsNone(get_shared_memory_buffer(msg))

    def test_polling_refreshes_shared_memory_without_metadata_callbacks(self):
        from lwrclpy.shared_memory import export_shared_memory_metadata, get_shared_memory_buffer

        sub = Subscription.__new__(Subscription)
        sub._shm_topic_name = "rt/test"
        sub._shm_auto_fields = ("data",)
        sub._shm_domain_id = 23
        sub._shm_latest_by_field = {}
        with patch("lwrclpy.shared_memory.read_latest_metadata") as read:
            for payload in (b"first", b"second"):
                allocation = export_shared_memory_metadata(payload, topic="rt/test")
                self.addCleanup(allocation.close)
                read.return_value = allocation.metadata
                msg = SimpleNamespace(data=b"")
                sub._attach_latest_shared_memory(msg)
                self.assertEqual(bytes(msg.data), payload)
                get_shared_memory_buffer(msg).close()
            read.assert_called_with("rt/test", "data", domain_id=23)

    def test_cuda_metadata_requires_matching_dual_payload(self):
        from lwrclpy.cuda_ipc import CudaIpcMetadata, get_cuda_buffer, payload_checksum

        metadata = CudaIpcMetadata.from_json(
            '{"topic":"rt/test","field":"data","token":"abc","handle_b64":"","data_ptr":1,"nbytes":4}'
        )
        sub = Subscription.__new__(Subscription)
        sub._cuda_ipc_latest_by_field = {"data": metadata}
        msg = SimpleNamespace(data=b"new!")
        sub._attach_latest_cuda_ipc(msg)
        self.assertIsNone(get_cuda_buffer(msg))
        metadata.payload_crc32 = payload_checksum(SimpleNamespace(data=b"old!"), "data")
        sub._cuda_ipc_latest_by_field["data"] = CudaIpcMetadata.from_json(metadata.to_json())
        sub._attach_latest_cuda_ipc(msg)
        self.assertEqual(msg.data, b"new!")
        self.assertIsNone(get_cuda_buffer(msg))
        for payload in (b"old!", b""):
            msg = SimpleNamespace(data=payload)
            sub._attach_latest_cuda_ipc(msg)
            self.assertIsNotNone(get_cuda_buffer(msg))

    def listener(self, callback=None, **kwargs):
        return _ReaderListener(
            lambda cb, msg: self.queue.append(cb),
            callback or self.received.append,
            SimpleNamespace,
            expose_fields=False,
            **kwargs,
        )

    def test_buffer_assignment_avoids_unused_conversions(self):
        target = SimpleNamespace(data=Mock())
        payload = memoryview(b"pixels")
        with patch("lwrclpy.message_utils._buffer_view") as convert:
            self.assertTrue(_assign(target, "data", payload))
            convert.assert_not_called()
        self.assertIs(payload, target.data.call_args.args[0])

    def test_buffer_assignment_stops_on_first_success(self):
        view = Mock()
        setter = Mock(side_effect=[TypeError, None])
        target = SimpleNamespace(data=setter)
        with patch("lwrclpy.message_utils._buffer_view", return_value=view):
            self.assertTrue(_assign(target, "data", object()))
        view.cast.assert_not_called()
        view.tobytes.assert_not_called()

    def test_strided_payload_falls_back_to_bytes(self):
        values = []

        def bytes_only(value):
            if type(value) is not bytes:
                raise TypeError
            values.append(value)

        target = SimpleNamespace(data=bytes_only)
        self.assertTrue(_assign(target, "data", memoryview(b"abcdef")[::2]))
        self.assertEqual([b"ace"], values)
        with self.assertRaises(TypeError):
            _assign(target, "data", 1, strict=True)

    def test_assigned_payload_precedes_stale_buffer(self):
        msg = SimpleNamespace(_lwrclpy_data_memoryview=Mock(return_value=b"old"))
        msg.data = b"new"
        self.assertEqual(b"new", _get_value(msg, "data"))
        msg._lwrclpy_data_memoryview.assert_not_called()
        del msg.data
        self.assertEqual(b"old", _get_value(msg, "data"))

    def test_failed_memoryview_is_not_retried(self):
        class Message:
            _lwrclpy_data_memoryview = Mock(side_effect=TypeError)

            def data(self):
                return b"fallback"

        self.assertEqual(b"fallback", _get_value(Message(), "data"))
        Message._lwrclpy_data_memoryview.assert_called_once_with()

    def test_invalid_callback_fails_before_creating_subscriber(self):
        participant = Mock()
        with self.assertRaises(TypeError):
            Subscription(participant, Mock(), Mock(), lambda: None, object, Mock())
        participant.create_subscriber.assert_not_called()

    def test_callback_defaults_preserved(self):
        def callback(msg, label="camera"):
            self.received.append(label)
        listener = self.listener(callback)
        listener._enqueue_user_callback(1, object())
        self.queue.pop()()
        self.assertEqual(["camera"], self.received)
        self.assertTrue(self.listener(lambda msg, info: None)._with_message_info)

    def test_batch_partial_filter_keeps_shared_loan(self):
        loan, rejected = Mock(), Mock()
        listener = self.listener(batch_callback=True, content_filter_predicate=bool)
        listener._enqueue_user_batch_callback([(0, None, loan), (1, None, loan), (0, None, rejected)])
        rejected.return_loan.assert_called_once_with()
        loan.return_loan.assert_not_called()
        self.queue.pop()()
        self.assertEqual([[1]], self.received)
        loan.return_loan.assert_called_once_with()

    @patch("lwrclpy.subscription.fastdds.SampleInfo", SimpleNamespace)
    @patch("lwrclpy.subscription._MAX_CALLBACKS_PER_DRAIN", 2)
    def test_invalid_samples_still_count_towards_drain_limit(self):
        for batch in (True, False):
            with self.subTest(batch=batch):
                self.received.clear()
                listener = self.listener(batch_callback=batch)
                listener.on_data_available(Reader(-1, -1, 3))
                while self.queue:
                    self.queue.pop(0)()
                self.assertEqual(1, len(self.received))
                sample = self.received[0][0] if batch else self.received[0]
                self.assertEqual(3, sample.value)

    @patch("lwrclpy.subscription.fastdds.SampleInfo", SimpleNamespace)
    def test_polling_obeys_content_filter(self):
        sub = Subscription.__new__(Subscription)
        sub._reader_lock = threading.Lock()
        sub._destroyed = False
        sub._reader = Reader(1, 2)
        sub._take_count = 0
        sub._content_filter_predicate = lambda msg: msg.value == 2
        sub._listener = self.listener(content_filter_predicate=sub._content_filter_predicate)
        self.assertEqual([2], [msg.value for msg, info in sub.take(2)])

    def test_batch_statistics_count_messages_only_on_delivery(self):
        sub = Subscription.__new__(Subscription)
        sub._listener = self.listener(batch_callback=True)
        sub._loaned_samples_cls_value = None
        sub._data_sharing_enabled = False
        sub._max_callbacks_per_drain = 2
        sub.reset_performance_stats()
        sub._listener._enqueue_user_batch_callback([(1, None), (2, None)])
        self.assertEqual(0, sub.performance_stats["message_count"])
        self.queue.pop()()
        self.assertEqual(2, sub.performance_stats["message_count"])
        self.assertEqual(1, sub.performance_stats["enqueued_callback_count"])
        sub.reset_performance_stats()
        self.assertEqual(0, sub.performance_stats["message_count"])

    def test_ros_endpoint_attributes(self):
        for endpoint in (Publisher, Subscription):
            obj = endpoint.__new__(endpoint)
            obj._topic = SimpleNamespace(get_name=lambda: "rt/ns/values")
            obj._msg_ctor = SimpleNamespace
            obj._qos_profile = SimpleNamespace()
            self.assertEqual("/ns/values", obj.topic_name)
            self.assertIs(SimpleNamespace, obj.msg_type)
            self.assertIs(obj._qos_profile, obj.qos_profile)

    def publisher(self):
        pub = Publisher.__new__(Publisher)
        pub._state_lock = threading.Lock()
        pub._no_active_writes = threading.Condition(pub._state_lock)
        pub._msg_ctor = SimpleNamespace
        pub._writer = Mock()
        pub._writer.write.return_value = True
        pub._destroyed = False
        pub._active_writes = pub._active_loans = pub._publish_count = 0
        return pub

    def test_missing_side_channel_skips_export(self):
        pub = self.publisher()
        pub._cuda_ipc_metadata_pub = pub._shm_metadata_pub = None
        pub.publish = Mock()
        msg = SimpleNamespace(data=b"payload")
        with patch("lwrclpy.shared_memory.export_shared_memory_metadata") as export:
            pub._shm_lock, pub._shm_sequence, pub._shm_topic_name = threading.Lock(), 0, ""
            self.assertFalse(pub.publish_shared_memory(msg, msg.data, publish_ros_payload=False))
            export.assert_not_called()
        self.assertFalse(pub.publish_cuda(msg, object(), publish_ros_payload=False))
        pub.publish.assert_called_once_with(msg)

    def test_invalid_ack_timeout_does_not_leak_writer_use(self):
        pub = self.publisher()
        with self.assertRaises(ValueError):
            pub.wait_for_all_acked(float("nan"))
        self.assertEqual(0, pub._active_writes)

    def test_concurrent_publish_cannot_reuse_loan(self):
        pub = self.publisher()
        loan = _LoanedMessage(pub, SimpleNamespace(), False)
        entered = threading.Event()
        finish = threading.Event()

        def write(msg):
            entered.set()
            finish.wait(2)
            return True

        pub._writer.write.side_effect = write
        worker = threading.Thread(target=pub.publish_loaned, args=(loan,))
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            with self.assertRaises(RuntimeError):
                pub.publish_loaned(loan)
            self.assertEqual(1, pub._active_loans)
        finally:
            finish.set()
            worker.join(2)
        pub._writer.write.assert_called_once()
        self.assertEqual(1, pub._publish_count)
        self.assertEqual(0, pub._active_loans)

    def test_loan_can_only_be_published_once(self):
        pub = self.publisher()
        loan = _LoanedMessage(pub, SimpleNamespace(), False)
        pub.publish_loaned(loan)
        with self.assertRaises(RuntimeError):
            pub.publish_loaned(loan)
        pub._writer.write.assert_called_once()
