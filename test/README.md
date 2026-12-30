# lwrclpy Examples Test Suite for macOS and Ubuntu

This directory contains test scripts for verifying that lwrclpy sample code runs correctly on macOS and Ubuntu.

## Test Scripts

- `test_examples_mac.py` - Test suite for macOS
- `test_examples_ubuntu.py` - Test suite for Ubuntu/Linux

Both scripts test the same examples but are optimized for their respective platforms.

## Requirements

### macOS
- macOS
- Python 3.11 or higher
- Virtual environment with lwrclpy installed

### Ubuntu
- Ubuntu 20.04 or higher
- Python 3.8 or higher
- Virtual environment with lwrclpy installed

## Regression tests

From the repository root, use an interpreter matching the installed Fast DDS
extension and generated message packages. Install NumPy to include the video
conversion tests.

```bash
python3 -m unittest discover -s test -v
```

If two local example processes fail to discover each other, the optional
Fast DDS profile below sets the initial peer to 127.0.0.1. Run these commands
from the repository root in both terminals before starting the server and
client. Use a domain ID shared by the test processes.

```bash
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
export FASTDDS_DEFAULT_PROFILES_FILE="$PWD/test/fastdds_loopback.xml"
export ROS_DOMAIN_ID=57
```

Run `python3 examples/services/set_bool/server.py` in one terminal and
`python3 examples/services/set_bool/client.py` in the other. Expect five
responses with alternating True and False flags. This profile only configures
discovery. Close the test terminals to discard the environment overrides.

## rclpy comparison

The [comparison driver](compare_rclpy_docker.sh) runs the same public API
benchmark with the current checkout, commit `9f79830`, and ROS 2 Jazzy.
It needs Docker with virtual CPU 3 available and a local Git history that
includes that commit. Run from the repository root. Download the trusted
[Linux wheel from v0.6.2](https://github.com/tatsuyai713/lwrclpy/releases/tag/v0.6.2)
for CPython 3.12 matching the container architecture. The recorded run used
the aarch64 wheel.

```bash
bash test/compare_rclpy_docker.sh /path/to/lwrclpy-0.6.2-cp312-cp312-linux_aarch64.whl > comparison.log
```

The driver pins the ROS image by digest, precompiles the Python sources and
runs with external networking disabled. It tests CPU 3 first and then the
default CPU affinity. Each pair of lines identifies the configuration and
reports JSON for one process. The labels `src`, `pre`, and `ros` correspond
to `lwrclpy`, `9f79830`, and `rclpy-jazzy` in the
[recorded data](benchmark_rclpy_results.csv). Compute the median of each
column by affinity and variant, dividing RSS in KiB by 1024 for MiB.

For a single run, use one command per isolated environment. Use an absolute
script path from outside this checkout for ROS 2, without the local rclpy
shim on PYTHONPATH. The benchmark checks which implementation was loaded.

```bash
# In the ROS 2 Jazzy environment
RMW_IMPLEMENTATION=rmw_fastrtps_cpp python3 /path/to/test/benchmark_rclpy.py --expect rclpy --count 3000

# In the lwrclpy environment, from the repository root
PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}" python3 test/benchmark_rclpy.py --expect lwrclpy --count 3000
```

## Publish and receive benchmark

Run from the repository root with the same environment as the regression tests.

```bash
python3 -m test.benchmark_pubsub --trials 7 --size 524288
```

This measures a prebuilt Int32, a shared memory signal, and a shared memory
message with a full DDS payload. Each trial times publishing, polling and
checking the scalar or the length and first and last bytes of the shared buffer.
The output reports median trial averages per message. Thread CPU time excludes
background DDS threads. Use the same machine, Python, DDS profile and byte
count when comparing revisions. Keep the shared memory history within the
available system capacity.

## How to Run Tests

### macOS

#### 1. Activate virtual environment

```bash
source ~/venv/bin/activate
```

#### 2. Run test script

```bash
cd /Users/tatsuyai/repos/lwrclpy-for-FastDDSv3
python3 test/test_examples_mac.py
```

Or

```bash
./test/test_examples_mac.py
```

### Ubuntu

#### 1. Activate virtual environment

```bash
source ~/venv/bin/activate
```

#### 2. Run test script

```bash
cd /path/to/lwrclpy-for-FastDDSv3
python3 test/test_examples_ubuntu.py
```

Or

```bash
./test/test_examples_ubuntu.py
```

## Test Coverage

The test script tests sample code in the following categories sequentially:

### 1. Import Test
- Basic import of lwrclpy and message types

### 2. Simple Publish Test
- Basic operations: node creation, publisher creation, message publishing

### 3. Basic Publisher/Subscriber
- `examples/pubsub/string/talker.py`
- `examples/pubsub/string/listener.py`

### 4. Timers
- `examples/timers/wall_timer.py`
- `examples/timers/wall_timer_listener.py`
- `examples/timers/oneshot_and_periodic.py`
- `examples/timers/oneshot_and_periodic_listener.py`

### 5. Parameters
- `examples/parameters/logger_and_params.py`

### 6. Executors
- `examples/executor/single_node_spin.py`
- `examples/executor/multithreaded_spin.py`

### 7. Guard Condition
- `examples/guard_condition/trigger_guard_condition.py`

### 8. Services
- `examples/services/set_bool/server.py`
- `examples/services/set_bool/client.py`
- `examples/services/trigger_bridge/bridge.py`

### 9. Actions
- `examples/actions/fibonacci_action_server.py`
- `examples/actions/fibonacci_action_client.py`

## Understanding Test Results

- ✓ (green): Test passed
- ✗ (red): Test failed
- ⚠ (yellow): Warning

At the end, a test summary displays the number of passed tests, failed tests, and success rate.

## Troubleshooting

### Import Errors

Check if lwrclpy is correctly installed:

```bash
pip list | grep lwrclpy
```

To reinstall:

```bash
pip uninstall -y lwrclpy
pip install /path/to/lwrclpy-0.1.1-cp311-cp311-macosx_26_0_universal2.whl
```

### Cannot Run from Project Directory

The test script automatically executes examples from the `/tmp` directory. This ensures the installed lwrclpy package is used instead of the source code.

### Timeout Errors

The example runner uses per-category timeouts for pub/sub pairs, service/action pairs, launch files, and standalone examples. In slow CI environments, set `LWRCLPY_TEST_TIMEOUT_SCALE` to multiply all runner timeouts without changing each test case.

## Notes

- Each test runs independently and does not affect others
- Video-related samples (`examples/video/`) have many dependencies and are not included in this test script
- Service and action tests only perform basic startup tests since server/client pairs are not run simultaneously

## Continuous Integration

These test scripts are used in GitHub Actions CI/CD pipeline:

- **Build, Test & Release Wheels**: Builds wheels for Ubuntu and macOS, runs platform-specific example tests, and publishes release assets after tests pass

See `.github/workflows/` directory for CI configuration details.

## Test Results Interpretation

All tests should pass (100% success rate) for a successful build:

- **Import Test**: Verifies basic lwrclpy functionality
- **Simple Publish Test**: Tests node creation and message publishing
- **Example Tests**: Each example should run without errors or timeouts

If any test fails, check:
1. Library dependencies are installed correctly
2. FastDDS v3 is properly configured
3. Python environment is set up correctly
