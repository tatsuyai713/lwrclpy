import unittest
from types import SimpleNamespace

try:
    import numpy as np
except ImportError:
    np = None


@unittest.skipIf(np is None, "video examples require NumPy")
class ImageConversionTests(unittest.TestCase):
    def setUp(self):
        from examples.video.image_conversion import image_msg_to_numpy
        self.decode = image_msg_to_numpy
        self.image = SimpleNamespace(
            encoding="rgb8", height=2, width=1, step=4,
            data=bytes([1, 2, 3, 0, 4, 5, 6, 0]),
        )

    def test_rgb_and_padding(self):
        self.assertEqual(self.decode(self.image).tolist(), [[[3, 2, 1]], [[6, 5, 4]]])

    def test_bgr_view(self):
        self.image.encoding = "bgr8"
        self.image.data = bytearray(self.image.data)
        frame = self.decode(self.image)
        self.image.data[4] = 42
        self.assertEqual(frame[1, 0, 0], 42)

    def test_invalid_layout(self):
        for key, value in (("encoding", "mono16"), ("step", 2), ("data", b"")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.decode(SimpleNamespace(**{**vars(self.image), key: value}))

    def test_generated_message_round_trip(self):
        from examples.video.image_conversion import numpy_to_image_msg
        from lwrclpy.message_utils import _get_value
        stamp = SimpleNamespace(sec=10, nanosec=123)
        frame = self.decode(self.image)
        image = numpy_to_image_msg(frame, stamp, "camera")
        header = _get_value(image, "header")
        self.assertEqual(_get_value(header, "frame_id"), "camera")
        self.assertEqual(_get_value(_get_value(header, "stamp"), "nanosec"), 123)
        self.assertEqual(self.decode(image).tolist(), frame.tolist())
