# lwrclpy — rclpy-Compatible API Without ROS 2 (Fast DDS v3)

[![CI](https://github.com/tatsuyai713/lwrclpy/actions/workflows/ci.yml/badge.svg)](https://github.com/tatsuyai713/lwrclpy/actions/workflows/ci.yml)

[日本語](README_JA.md)

**lwrclpy** (Lightweight rclpy) is an rclpy-compatible Python library built directly on Fast DDS v3. Develop robot applications using the same rclpy API without installing ROS 2.

---

## 🎯 What is lwrclpy?

lwrclpy reimplements the "rclpy" API (ROS 2's Python client library) on top of Fast DDS v3. You can use the familiar rclpy API while avoiding ROS 2's complex build system and dependencies.

### 💡 When to Use lwrclpy

- **Develop ROS 2 apps on macOS** — ROS 2 doesn't officially support macOS
- **Avoid full ROS 2 installation** — Single pip package, minimal dependencies
- **Port existing rclpy code** — API-compatible, minimal code changes needed
- **Lightweight robot communication** — Only Python and Fast DDS required
- **Interoperate with ROS 2 nodes** — Works on the same DDS/RTPS network

---

## 📊 Comparison with rclpy

### Feature Comparison

| Feature | lwrclpy | rclpy (ROS 2) | Notes |
|---------|---------|---------------|-------|
| **Installation** | `pip install` only | Full ROS 2 install required | lwrclpy has fewer dependencies |
| **macOS Support** | ✅ Full support | ⚠️ Unofficial/difficult | lwrclpy supports Apple Silicon |
| **Ubuntu/Linux Support** | ✅ Full support | ✅ Full support | Both work fine |
| **Windows Support** | 🚧 In development | ✅ Supported | - |
| **ROS 2 Interop** | ✅ Via DDS | - | Same domain ID connects |
| **Publisher/Subscriber** | ✅ | ✅ | API compatible |
| **Service Server/Client** | ✅ | ✅ | API compatible |
| **Action Server/Client** | ✅ | ✅ | API compatible |
| **Timer** | ✅ | ✅ | OneShot/Periodic supported |
| **Parameters** | ✅ | ✅ | Basic features supported |
| **Executor** | ✅ | ✅ | Single/MultiThreaded supported |
| **Callback Groups** | ✅ | ✅ | MutuallyExclusive/Reentrant |
| **Guard Conditions** | ✅ | ✅ | Thread synchronization |
| **QoS Profiles** | ✅ | ✅ | Major policies supported |
| **Zero-Copy Communication** | ✅ DataSharing/SHM internally | ⚠️ no public Python loan API | App code uses standard `publish(msg)` |
| **Clock/Time/Duration** | ✅ | ✅ | ROS Time/Sim Time supported |
| **Logging** | ✅ | ✅ | Levels/throttling supported |
| **Context/Domain ID** | ✅ | ✅ | Multiple contexts supported |
| **Launch System** | ✅ | ✅ | launch/launch_ros API compatible |
| **TF (`tf2_py` / `tf2_ros`)** | ✅ | ✅ | `Buffer`, broadcasters, and listeners bundled in the lwrclpy wheel |
| **Lifecycle Nodes** | ❌ Not supported | ✅ | Planned for future |
| **Component Nodes** | ❌ Not supported | ✅ | Planned for future |
| **ros2 CLI** | ❌ Not needed | ✅ | lwrclpy doesn't require CLI |

### Performance measurements

We sent one `std_msgs/Int32` at a time within a single process and measured from just before `publish()` to callback entry. **With default CPU affinity, median latency was 44.33 µs for lwrclpy and 116.29 µs for ROS 2 Jazzy rclpy.**

| CPU affinity | Implementation | p50 (µs) | p95 (µs) | p99 (µs) | CPU (µs/message) | RSS (MiB) | Setup (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| Default | **lwrclpy** | 44.33 | 127.25 | 271.83 | 72.17 | 57.51 | 193.44 |
| Default | lwrclpy `9f79830` | 60.33 | 204.92 | 386.50 | 97.18 | 61.07 | 190.86 |
| Default | rclpy Jazzy | 116.29 | 355.00 | 560.08 | 162.01 | 62.48 | 253.77 |
| 1 vCPU | **lwrclpy** | 46.25 | 121.88 | 260.17 | 73.26 | 57.51 | 160.43 |
| 1 vCPU | lwrclpy `9f79830` | 57.00 | 167.33 | 314.71 | 91.62 | 61.07 | 166.42 |
| 1 vCPU | rclpy Jazzy | 106.25 | 335.92 | 588.42 | 157.30 | 62.49 | 259.63 |

- Each configuration ran in five fresh processes. Each run checked all values in 3,000 timed exchanges after 300 warm-ups. Entries are medians of the five per-run statistics. The p99 column gives the 99th percentile of latency.
- CPU time is the process-wide average per exchange, including message construction and validation. RSS is resident memory after warm-up. Setup runs from Python module imports through endpoint creation, excluding the wait for discovery.
- We used Docker on Apple M4 (Linux arm64, 10 vCPUs, Python 3.12.3), `SingleThreadedExecutor` and QoS depth 10. The pinned runs used only virtual CPU 3. ROS 2 used `rclpy` 7.1.13 and `rmw_fastrtps_cpp` 8.4.6. Both lwrclpy versions used the v0.6.2 native libraries and generated types.
- With default CPU affinity, setup took 2.58 ms longer than in `9f79830`.
- These results cover small messages on one node. Host load affects tail latency in particular. Separate processes, network transport and large images require their own measurements.

[All 30 runs (CSV)](test/benchmark_rclpy_results.csv) · [Benchmark code](test/benchmark_rclpy.py) · [Reproduction steps](test/README.md#rclpy-comparison)

### Tested Environments

| OS | Version | Python | Status |
|----|---------|--------|--------|
| **Ubuntu** | 24.04 LTS | 3.12 | ✅ Full support |
| **macOS** | Sonoma 14+ | 3.11 | ✅ Full support (Apple Silicon) |

---

## 📦 Quick Start

### With Pre-built Wheel

```bash
# 1) Create and activate venv (recommended)
python3 -m venv venv
source venv/bin/activate

# 2) Install the wheel
pip install dist/lwrclpy-*.whl

# 3) Run examples (in two terminals)
# Terminal A (receiver)
python3 examples/pubsub/string/listener.py

# Terminal B (sender)
python3 examples/pubsub/string/talker.py
```

### Verify Installation

```bash
python3 -c "
import rclpy
from std_msgs.msg import String

rclpy.init()
node = rclpy.create_node('test_node')
print('✅ lwrclpy is working!')
print(f'Node name: {node.get_name()}')
node.destroy_node()
rclpy.shutdown()
"
```

---

## 🔧 Build Instructions

### Ubuntu

```bash
# 1) Fetch submodules
git submodule update --init --recursive

# 2) Install Fast DDS v3 toolchain
bash scripts/install_fastdds_v3_colcon.sh

# 3) Create venv
python3 -m venv venv
source venv/bin/activate
pip install setuptools

# 4) Generate and install ROS DataTypes
bash scripts/install_ros_data_types.sh

# 5) Build runtime-bundled wheel
bash scripts/make_pip_package_with_runtime.sh

# 6) Install
pip install dist/lwrclpy-*.whl
```

### macOS (Apple Silicon / Intel)

```bash
# 1) Install dependencies via Homebrew
brew install cmake ninja git pkg-config tinyxml2 wget curl swig gradle openssl@3 python@3.11

# 2) Fetch submodules
git submodule update --init --recursive

# 3) Build Fast DDS v3
bash scripts/mac/mac_install_fastdds_v3_colcon.sh

# 4) Create venv
python3 -m venv venv
source venv/bin/activate
pip install setuptools

# 5) Generate and install ROS DataTypes
bash scripts/mac/mac_install_ros_data_types.sh

# 6) Build runtime-bundled wheel
bash scripts/mac/mac_make_pip_package_with_runtime.sh

# 7) Install
pip install dist/lwrclpy-*-macosx*.whl
```

---

## 📚 Basic Usage

### Publisher / Subscriber

```python
#!/usr/bin/env python3
import rclpy
from std_msgs.msg import String

# Initialize
rclpy.init()
node = rclpy.create_node('example_node')

# Create publisher
pub = node.create_publisher(String, 'chatter', 10)

# Create subscriber
def callback(msg):
    print(f'Received: {msg.data}')

sub = node.create_subscription(String, 'chatter', callback, 10)

# Publish message
msg = String()
msg.data = 'Hello, lwrclpy!'
pub.publish(msg)

# Spin (process callbacks)
rclpy.spin(node)

# Cleanup
node.destroy_node()
rclpy.shutdown()
```

### Service Server / Client

```python
#!/usr/bin/env python3
import rclpy
from std_srvs.srv import SetBool

rclpy.init()
node = rclpy.create_node('service_example')

# Service server
def handle_service(request, response):
    response.success = request.data
    response.message = 'OK' if request.data else 'NG'
    return response

server = node.create_service(SetBool, 'set_bool', handle_service)

# Service client
client = node.create_client(SetBool, 'set_bool')
client.wait_for_service()

request = SetBool.Request()
request.data = True
future = client.call_async(request)

rclpy.spin_until_future_complete(node, future)
print(f'Result: {future.result().message}')

node.destroy_node()
rclpy.shutdown()
```

### Timer

```python
#!/usr/bin/env python3
import rclpy

rclpy.init()
node = rclpy.create_node('timer_example')

count = 0

def timer_callback():
    global count
    count += 1
    print(f'Timer fired: {count} times')

# 1-second periodic timer
timer = node.create_timer(1.0, timer_callback)

rclpy.spin(node)
node.destroy_node()
rclpy.shutdown()
```

### Migrating existing code

- For a separate domain, pass an initialized context to `rclpy.create_node("camera", context=ctx)`. Calling `ctx.shutdown()` also destroys nodes in that context.
- Annotate a timer callback argument with `rclpy.timer.TimerInfo` to receive expected and actual call times.
- Catch `TimeoutError` when using `Client.call(request, timeout_sec=1.0)`. Legacy servers that omit request IDs can cause `RuntimeError` when replies are ambiguous.
- Upgrade both endpoints together for shared memory and CUDA IPC. Metadata topic names for nested topics have changed, and shared memory records are now scoped by domain.
- With Fast DDS `WriteParams`, shared memory uses DDS sample IDs. Both processes must share a temporary directory. Set `LWRCLPY_SHM_KEEPALIVE` (default 32) to cover the largest expected backlog. If the publisher releases a block before receipt, its metadata-only message arrives with an empty payload field.
- Specify the timer period in seconds. Both `time_since_last_call()` and `time_until_next_call()` return nanoseconds. A canceled timer returns `None` from `time_until_next_call()`.
- Use `sec, nsec = stamp.seconds_nanoseconds()`. Comparing or subtracting times from different clock types raises `TypeError`.
- `declare_parameters("cam", [("gain", 1)])` declares `cam.gain`. Duplicate declarations and type changes to statically typed parameters are rejected.

### Action Server / Client

```python
#!/usr/bin/env python3
import rclpy
from rclpy.action import ActionClient
from action_tutorials_interfaces.action import Fibonacci

rclpy.init()
node = rclpy.create_node('action_example')

# Action client
action_client = ActionClient(node, Fibonacci, 'fibonacci')
action_client.wait_for_server()

# Send goal
goal = Fibonacci.Goal()
goal.order = 10

future = action_client.send_goal_async(goal)
rclpy.spin_until_future_complete(node, future)

goal_handle = future.result()
result_future = goal_handle.get_result_async()
rclpy.spin_until_future_complete(node, result_future)

print(f'Result: {result_future.result().result.sequence}')

node.destroy_node()
rclpy.shutdown()
```

---

## 🚀 Advanced Features

### Zero-Copy Friendly Communication

Portable rclpy-compatible code should use the standard publish API:

```python
msg = Image()
msg.data = large_data
publisher.publish(msg)
```

lwrclpy enables Fast DDS DataSharing/SHM internally when available.  ROS 2
`rclpy` does not expose a public `loan_message()` API, so portable examples use
the standard `publish(msg)` API.

### Automatic Zero-Copy

lwrclpy forces Fast DDS DataSharing on the writer and reader QoS when the Fast
DDS Python API exposes it.  When a generated type is fixed-size/plain and the
rebuilt bindings include middleware loan helpers, lwrclpy automatically uses
DataWriter/DataReader loaning behind the normal `publish(msg)` and subscription
callback APIs.

```python
msg = Image()
msg.data = large_data
publisher.publish(msg)
```

Variable-size types such as `sensor_msgs/Image` and `std_msgs/String` do not use
automatic loaning.  They still work through the normal rclpy-compatible path.

To verify the automatic zero-copy path on your environment:

```bash
python3 examples/lwrclpy_extensions/zero_copy_extension_publisher.py --require-complete-zero-copy
```

After rebuilding Fast-DDS-python and the generated message bindings with the
loan helper patches, the experimental loaned-message path can be checked with:

```bash
python3 examples/lwrclpy_extensions/zero_copy_extension_publisher.py --require-zero-copy --require-loaned-message
```

To check subscriber-side loaned receive as well:

```bash
python3 examples/lwrclpy_extensions/zero_copy_extension_publisher.py --require-zero-copy --require-loaned-receive
```

To require and exercise the complete zero-copy path, including DataWriter loan,
DataSharing, and DataReader loan:

```bash
python3 examples/lwrclpy_extensions/zero_copy_extension_publisher.py --require-complete-zero-copy
```

If Fast DDS DataSharing could not be enabled, the command fails instead of
pretending zero-copy was used.

### QoS Profiles

```python
from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy

# Custom QoS
qos = QoSProfile(
    depth=10,
    reliability=ReliabilityPolicy.RELIABLE,
    durability=DurabilityPolicy.TRANSIENT_LOCAL
)

pub = node.create_publisher(String, 'topic', qos)
```

### Multi-Threaded Executor

```python
from rclpy.executors import MultiThreadedExecutor
from rclpy.callback_groups import MutuallyExclusiveCallbackGroup

# Callback group
group = MutuallyExclusiveCallbackGroup()

# Assign group to timer
timer = node.create_timer(1.0, callback, callback_group=group)

# Multi-threaded execution
executor = MultiThreadedExecutor(num_threads=4)
executor.add_node(node)
executor.spin()
```

### Context and Domain ID

```python
from rclpy.context import Context

# Create context with custom Domain ID
context = Context()
rclpy.init(context=context, domain_id=42)

node = rclpy.create_node('isolated_node', context=context)
```

### Launch System

Use the same Launch API as ROS 2 to start multiple processes and nodes.

**Search directories (important)**  
`launch_ros.actions.Node` searches **only under the current working directory**.  
Provide `executable` as a relative/absolute path or adjust the current directory before запуск.

```python
#!/usr/bin/env python3
# my_launch.py
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, LogInfo
from launch.substitutions import LaunchConfiguration
from launch.conditions import IfCondition
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        # Declare arguments
        DeclareLaunchArgument('verbose', default_value='true'),
        
        # Conditional log output
        LogInfo(
            condition=IfCondition(LaunchConfiguration('verbose')),
            msg='Starting application...'
        ),
        
        # Launch publisher node
        Node(
            package='pubsub/string',
            executable='talker',
            name='talker',
            parameters=[{'rate': 1.0}],
        ),

        # Launch subscriber node
        Node(
            package='pubsub/string',
            executable='listener',
            name='listener',
        ),
    ])

if __name__ == '__main__':
    from launch import LaunchService
    ls = LaunchService()
    ls.include_launch_description(generate_launch_description())
    ls.run()
```

**Running:**
```bash
# Basic execution (searches under current working directory)
python3 my_launch.py

# With arguments
python3 my_launch.py verbose:=false
```

### TF (`tf2_py` / `tf2_ros`)

lwrclpy bundles `tf2_py` / `tf2_ros` compatibility packages that follow the
Python API shape from ROS 2 geometry2. You can use the common TF
broadcaster/listener pattern without installing ROS 2.

Main supported APIs:

- `tf2_ros.Buffer`
- `tf2_ros.TransformBroadcaster`
- `tf2_ros.StaticTransformBroadcaster`
- `tf2_ros.TransformListener`
- `tf2_ros.StaticTransformListener`
- `tf2_py.BufferCore`

Basic example:

```python
import rclpy
from geometry_msgs.msg import TransformStamped
from rclpy.node import Node
from rclpy.time import Time
from tf2_ros import Buffer, TransformBroadcaster, TransformListener

rclpy.init()
node = Node("tf_example")

buffer = Buffer(node=node)
listener = TransformListener(buffer, node)
broadcaster = TransformBroadcaster(node)

tf = TransformStamped()
tf.header.frame_id = "world"
tf.child_frame_id = "camera"
tf.transform.translation.x = 1.0
tf.transform.rotation.w = 1.0

broadcaster.sendTransform(tf)
rclpy.spin_once(node, timeout_sec=0.1)

if buffer.can_transform("world", "camera", Time()):
    result = buffer.lookup_transform("world", "camera", Time())
    print(result.child_frame_id)
```

Smoke test:

```bash
python3 examples/tf2/tf2_listener_broadcaster_demo.py
```

This is a pure-Python implementation intended to work from the lwrclpy wheel.
It stores the latest transform and supports chained frame lookup. Advanced time
interpolation from geometry2's C++ `tf2_py` extension and the
`tf2_msgs/action/LookupTransform` based `BufferClient` are not implemented yet.

---

## 🔗 ROS 2 Interoperability

lwrclpy nodes communicate with ROS 2 nodes on the same DDS/RTPS network.

### Configuration

```bash
# Match Domain IDs
export ROS_DOMAIN_ID=0      # ROS 2 side
export LWRCL_DOMAIN_ID=0    # lwrclpy side
```

### Communication Example

```bash
# Terminal A: ROS 2 listener
ros2 run demo_nodes_cpp listener

# Terminal B: lwrclpy talker
python3 examples/pubsub/string/talker.py
```

### Notes

- **Topic name/type**: Must match exactly
- **QoS**: Use compatible settings (especially Reliability/Durability)
- **Discovery time**: DDS discovery may take a few seconds

---

## 📖 Examples

See [examples/README.md](examples/README.md) for details.

| Category | Example | Description |
|----------|---------|-------------|
| **Pub/Sub** | `pubsub/string/` | Basic string messages |
| **Pub/Sub** | `pubsub/typed_messages/` | Various ROS message types |
| **Pub/Sub** | `pubsub/zero_copy/` | Zero-copy friendly publishing with standard rclpy API |
| **Service** | `services/set_bool/` | SetBool service |
| **Service** | `services/trigger/` | Trigger service |
| **Action** | `actions/` | Fibonacci action |
| **Timer** | `timers/` | Periodic/OneShot timers |
| **Executor** | `executor/` | Single/MultiThreaded |
| **QoS** | `qos/` | Various QoS profiles |
| **Parameters** | `parameters/` | Node parameters |
| **Launch** | `launch/` | ROS 2 compatible Launch system |
| **TF** | `tf2/` | `tf2_py` / `tf2_ros` compatible broadcaster/listener |
| **Logging** | `logging/` | Log level settings |
| **Clock** | `clock/` | ROS Time/Sim Time |
| **Context** | `context/` | Domain ID settings |
| **Guard Condition** | `guard_condition/` | Thread synchronization |

---

## 🧪 Testing

```bash
# Ubuntu
python3 test/test_examples_ubuntu.py

# macOS
python3 test/test_examples_mac.py
```

---

## 🐛 Troubleshooting

### `ModuleNotFoundError: std_msgs`

Use the runtime-bundled wheel or run `bash scripts/install_ros_data_types.sh`.

### `ImportError: libXxx.so` (source builds)

Ensure `/opt/fast-dds-v3-libs/lib` is in `LD_LIBRARY_PATH`.

### DDS Discovery Fails

- Verify Domain IDs match
- Check firewall isn't blocking UDP ports 7400+
- Ensure you're on the same network

### Slow Startup on macOS

Initial DDS discovery may take a few seconds on macOS. For inter-process communication, add `time.sleep(1.0)` to wait for discovery.

---

## 📄 License

- This repository: Apache-2.0
- Generated code includes eProsima Fast-DDS templates
- The rclpy compatibility layer is an Apache-2.0-compatible shim matching the
  public ROS 2 rclpy API surface
  - Details: `THIRD_PARTY_NOTICES.md`
  - Package license: `rclpy/LICENSE`
- `tf2_py` / `tf2_ros` compatibility packages are derived from the
  BSD-licensed ROS 2 geometry2 Python APIs/implementation
  - Details: `THIRD_PARTY_NOTICES.md`
  - Package licenses: `tf2_py/LICENSE`, `tf2_ros/LICENSE`

---

## 🙏 Acknowledgments

- [eProsima Fast DDS](https://github.com/eProsima/Fast-DDS) - High-performance DDS middleware
- [ROS 2](https://ros.org/) - Robot development framework
- [rclpy](https://github.com/ros2/rclpy) - Official ROS 2 Python client library
- [geometry2](https://github.com/ros2/geometry2) - TF / tf2_ros Python API
