#!/usr/bin/env bash
# Run from the repository root. Pass a trusted Python 3.12 Linux wheel
# matching the architecture of the ROS container.
set -eu
wheel=${1:?Usage: bash test/compare_rclpy_docker.sh /path/to/lwrclpy.whl}
root=$(git rev-parse --show-toplevel)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
git -C "$root" archive 9f79830 lwrclpy rclpy | tar -x -C "$tmp"
wheel=$(cd "$(dirname "$wheel")" && pwd)/$(basename "$wheel")
test -f "$wheel"

for affinity in cpu3 default; do
    options=(--rm --network none --shm-size=256m)
    if [[ $affinity == cpu3 ]]; then
        options+=(--cpuset-cpus=3)
    fi
    docker run "${options[@]}" \
        -v "$wheel:/bindings.whl:ro" -v "$tmp:/pre:ro" \
        -v "$root/lwrclpy:/src/lwrclpy:ro" -v "$root/rclpy:/src/rclpy:ro" \
        -v "$root/test/benchmark_rclpy.py:/bench.py:ro" \
        --entrypoint /bin/bash ros:jazzy-ros-core@sha256:885b17f20c86b1217a9d4f4caee65069828fa0141d8d64e1bb3b85fa8af61765 -c '
        set -e
        export ROS_DOMAIN_ID=31
        mkdir -p /opt/bench
        cd /opt/bench
        python3 -m zipfile -e /bindings.whl wheel
        cp -r /src /pre .
        python3 -m compileall -q src pre wheel/std_msgs wheel/fastdds wheel/builtin_interfaces
        for version in src pre ros ros pre src pre ros src src ros pre ros src pre; do
            echo "$1 $version"
            (
                if [ "$version" = ros ]; then
                    source /opt/ros/jazzy/setup.bash
                    export RMW_IMPLEMENTATION=rmw_fastrtps_cpp
                    exec python3 /bench.py --count 3000 --expect rclpy
                fi
                export LD_LIBRARY_PATH=/opt/bench/wheel/lwrclpy/_vendor/lib
                export PYTHONPATH=/opt/bench/$version:/opt/bench/wheel
                exec python3 /bench.py --count 3000 --expect lwrclpy
            )
        done
    ' -- "$affinity"
done
