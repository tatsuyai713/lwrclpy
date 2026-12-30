"""Subscribe to sensor_msgs/Image, run YOLO, and publish annotated frames."""

import argparse

import rclpy
from lwrclpy.message_utils import _get_value
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import Image

if __package__:
    from .image_conversion import image_msg_to_numpy, numpy_to_image_msg
else:
    from image_conversion import image_msg_to_numpy, numpy_to_image_msg


def default_device() -> str:
    try:
        import torch

        if torch.backends.mps.is_available():
            return "mps"
        if torch.cuda.is_available():
            return "cuda"
    except ImportError:  # pragma: no cover
        pass
    return "cpu"


class VideoYoloDetector(Node):
    def __init__(self, in_topic: str, out_topic: str, model_path: str, device: str):
        from ultralytics import YOLO

        super().__init__("mac_video_yolo_detector")
        self.model = YOLO(model_path)
        self.device = device
        if self.device != "cpu":
            self.model.to(self.device)
        sensor_qos = qos_profile_sensor_data
        self.subscription = self.create_subscription(Image, in_topic, self.handle_frame, sensor_qos)
        self.publisher = self.create_publisher(Image, out_topic, sensor_qos)
        self._count = 0

    def handle_frame(self, msg: Image):
        self._count += 1
        if self._count <= 5 or self._count % 30 == 0:
            self.get_logger().info(f"Received frame {self._count}")
        try:
            frame = image_msg_to_numpy(msg)
        except (TypeError, ValueError, OverflowError) as exc:
            self.get_logger().warning(f"Skipping invalid image: {exc}", throttle_duration_sec=1.0)
            return
        results = self.model(frame, verbose=False, device=self.device)[0]
        annotated = results.plot()
        header = _get_value(msg, "header")
        annotated_msg = numpy_to_image_msg(
            annotated, _get_value(header, "stamp"), _get_value(header, "frame_id")
        )
        self.publisher.publish(annotated_msg)
        if self._count <= 5 or self._count % 30 == 0:
            self.get_logger().info(f"Published annotated frame {self._count}")


def main():
    parser = argparse.ArgumentParser(description="Run YOLO on sensor_msgs/Image over rclpy")
    parser.add_argument(
        "--input-topic",
        "-i",
        default="video/image_raw",
        help="Image topic to subscribe to",
    )
    parser.add_argument(
        "--output-topic",
        "-o",
        default="video/image_annotated",
        help="Annotated image topic",
    )
    parser.add_argument(
        "--model",
        "-m",
        default="yolov8n.pt",
        help="Ultralytics model path/spec (default: yolov8n.pt)",
    )
    parser.add_argument(
        "--device",
        "-d",
        default=default_device(),
        help="Inference device (cpu/mps/cuda)",
    )
    args = parser.parse_args()

    rclpy.init()
    node = None
    try:
        node = VideoYoloDetector(args.input_topic, args.output_topic, args.model, args.device)
        rclpy.spin(node)
    finally:
        if node is not None:
            node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
