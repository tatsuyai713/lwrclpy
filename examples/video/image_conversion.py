"""Convert BGR frames to ROS images and decode padded RGB/BGR images."""

import numpy as np
from lwrclpy.message_utils import _get_value, _assign_required
from sensor_msgs.msg import Image


def image_msg_to_numpy(msg: Image) -> np.ndarray:
    """Return BGR pixels, excluding any padding at the end of each row."""
    encoding = _get_value(msg, "encoding")
    height = _get_value(msg, "height")
    width = _get_value(msg, "width")
    step = _get_value(msg, "step")
    data = _get_value(msg, "data")
    if encoding not in ("bgr8", "rgb8"):
        raise ValueError(f"unsupported image encoding: {encoding}")
    row_bytes = width * 3
    if width <= 0 or height <= 0 or step < row_bytes:
        raise ValueError("invalid image dimensions or step")
    try:
        pixels = np.frombuffer(data, np.uint8)
    except TypeError:
        # Some generated bindings expose sequence<uint8> as a Python list.
        pixels = np.asarray(data, dtype=np.uint8)
    if pixels.size != height * step:
        raise ValueError("image size does not match height and step")
    rows = pixels.reshape(height, step)
    frame = rows[:, :row_bytes].reshape(height, width, 3)
    return frame if encoding == "bgr8" else frame[:, :, ::-1].copy()


def numpy_to_image_msg(frame: np.ndarray, stamp, frame_id="video_frame") -> Image:
    msg = Image()
    header = _get_value(msg, "header")
    header_stamp = _get_value(header, "stamp")
    for field in ("sec", "nanosec"):
        _assign_required(header_stamp, field, _get_value(stamp, field))
    _assign_required(header, "stamp", header_stamp)
    _assign_required(header, "frame_id", frame_id)
    _assign_required(msg, "header", header)
    msg.height, msg.width = frame.shape[:2]
    msg.encoding = "bgr8"
    msg.step = frame.shape[1] * 3
    msg.data = frame.tobytes()
    return msg
