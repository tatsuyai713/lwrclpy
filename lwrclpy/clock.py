import asyncio
import time
import threading
from dataclasses import dataclass
from enum import Enum
from typing import Optional, Callable, List

from .context import Context, get_default_context
from .duration import Duration


class ClockType(Enum):
    """Clock type enumeration matching rclpy.clock.ClockType."""
    ROS_TIME = 1
    SYSTEM_TIME = 2
    STEADY_TIME = 3


class ClockChange(Enum):
    ROS_TIME_NO_CHANGE = 1
    ROS_TIME_ACTIVATED = 2
    ROS_TIME_DEACTIVATED = 3
    SYSTEM_TIME_NO_CHANGE = 4


@dataclass
class JumpThreshold:
    min_forward: Optional["Duration"] = None
    min_backward: Optional["Duration"] = None
    on_clock_change: bool = True

    def __post_init__(self):
        if self.min_forward is not None and self.min_forward.nanoseconds <= 0:
            raise ValueError("min_forward must be positive")
        if self.min_backward is not None and self.min_backward.nanoseconds >= 0:
            raise ValueError("min_backward must be negative")
        if not self.on_clock_change and self.min_forward is None and self.min_backward is None:
            raise ValueError("Specify a jump threshold or enable on_clock_change")

    def matches(self, delta, changed):
        if changed:
            return self.on_clock_change
        return ((self.min_forward is not None and delta >= self.min_forward.nanoseconds)
                or (self.min_backward is not None and delta <= self.min_backward.nanoseconds))


@dataclass
class TimeJump:
    clock_change: ClockChange = ClockChange.ROS_TIME_NO_CHANGE
    delta: Optional["Duration"] = None


class JumpHandle:
    def __init__(self, clock: "Clock", threshold: JumpThreshold, pre_callback=None, post_callback=None):
        if pre_callback is None and post_callback is None:
            raise ValueError("Provide a pre_callback or post_callback")
        if any(cb is not None and not callable(cb) for cb in (pre_callback, post_callback)):
            raise ValueError("Jump callbacks must be callable")
        self.threshold = threshold
        self._clock = clock
        self._pre_callback = pre_callback
        self._post_callback = post_callback

    def unregister(self):
        self._clock.remove_time_jump_callback(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.unregister()


class Time:
    """Represents a point in time."""
    
    __slots__ = ("_nanoseconds", "_clock_type")
    
    def __init__(self, *, seconds: float = 0.0, nanoseconds: int = 0, clock_type: ClockType = ClockType.SYSTEM_TIME):
        if not isinstance(clock_type, ClockType):
            raise TypeError("clock_type must be a ClockType")
        if seconds < 0 or nanoseconds < 0:
            raise ValueError("Time cannot be negative")
        total_ns = int(nanoseconds)
        total_ns += int(seconds * 1_000_000_000)
        if total_ns >= 2**63:
            raise OverflowError("Time exceeds signed 64-bit nanoseconds")
        self._nanoseconds = total_ns
        self._clock_type = clock_type

    @property
    def nanoseconds(self) -> int:
        return self._nanoseconds

    def seconds_nanoseconds(self) -> tuple:
        """Return (seconds, nanoseconds) tuple."""
        return (self._nanoseconds // 1_000_000_000, self._nanoseconds % 1_000_000_000)

    @property
    def clock_type(self) -> ClockType:
        return self._clock_type

    def to_msg(self):
        """Convert to builtin_interfaces/Time message."""
        from builtin_interfaces.msg import Time as TimeMsg

        sec, nanosec = divmod(self._nanoseconds, 1_000_000_000)
        if not -(2**31) <= sec < 2**31:
            raise OverflowError("Seconds are outside the builtin_interfaces int32 range")
        msg = TimeMsg()
        for field, value in (("sec", sec), ("nanosec", nanosec)):
            accessor = getattr(msg, field)
            if callable(accessor):
                accessor(value)
            else:
                setattr(msg, field, value)
        return msg

    @classmethod
    def from_msg(cls, msg, clock_type: ClockType = ClockType.ROS_TIME) -> "Time":
        """Create Time from builtin_interfaces/Time message."""
        from builtin_interfaces.msg import Time as TimeMsg

        # A nested SWIG message may be registered by another generated module.
        if not isinstance(msg, TimeMsg) and not (
            type(msg).__name__ == "Time" and hasattr(msg, "this")
        ):
            raise TypeError("Expected a builtin_interfaces.msg.Time message")
        sec = msg.sec
        nanosec = msg.nanosec
        if callable(sec):
            sec = sec()
        if callable(nanosec):
            nanosec = nanosec()
        return cls(seconds=sec, nanoseconds=nanosec, clock_type=clock_type)

    def _check_clock(self, other):
        if self.clock_type != other.clock_type:
            raise TypeError("Time points use different clock types")

    def __eq__(self, other):
        if not isinstance(other, Time):
            return NotImplemented
        self._check_clock(other)
        return self._nanoseconds == other._nanoseconds

    def __ne__(self, other):
        if not isinstance(other, Time):
            return NotImplemented
        self._check_clock(other)
        return self._nanoseconds != other._nanoseconds

    def __lt__(self, other):
        if not isinstance(other, Time):
            return NotImplemented
        self._check_clock(other)
        return self._nanoseconds < other._nanoseconds

    def __le__(self, other):
        if not isinstance(other, Time):
            return NotImplemented
        self._check_clock(other)
        return self._nanoseconds <= other._nanoseconds

    def __gt__(self, other):
        if not isinstance(other, Time):
            return NotImplemented
        self._check_clock(other)
        return self._nanoseconds > other._nanoseconds

    def __ge__(self, other):
        if not isinstance(other, Time):
            return NotImplemented
        self._check_clock(other)
        return self._nanoseconds >= other._nanoseconds

    def __sub__(self, other):
        if isinstance(other, Time):
            self._check_clock(other)
            return Duration(nanoseconds=self._nanoseconds - other._nanoseconds)
        if isinstance(other, Duration):
            return Time(nanoseconds=self._nanoseconds - other.nanoseconds, clock_type=self._clock_type)
        return NotImplemented

    def __add__(self, other):
        if isinstance(other, Duration):
            return Time(nanoseconds=self._nanoseconds + other.nanoseconds, clock_type=self._clock_type)
        return NotImplemented

    __radd__ = __add__

    def __repr__(self):
        sec, nsec = self.seconds_nanoseconds()
        return f"Time(seconds={sec}, nanoseconds={nsec}, clock_type={self._clock_type.name})"


# Alias for backward compatibility
_TimePoint = Time


_SLEEP_CHECK_INTERVAL_SEC = 0.1


class Clock:
    """Time provider similar to rclpy.clock.Clock.
    
    Supports system time, steady time, and simulated time for testing.
    """

    def __init__(self, *, clock_type: ClockType = ClockType.SYSTEM_TIME,
                 context: Optional[Context] = None):
        self._clock_type = clock_type
        self._context = get_default_context() if context is None else context
        self._lock = threading.RLock()
        self._clock_epoch = 0
        self._time_update_condition = threading.Condition(self._lock)
        self._ros_time_override: Optional[int] = None
        self._ros_time_is_active = False
        self._time_jump_callbacks: List[Callable | JumpHandle] = []
        self._update_lock = threading.RLock()

    @property
    def clock_type(self) -> ClockType:
        return self._clock_type

    @property
    def ros_time_is_active(self) -> bool:
        """Return True if ROS time override is active."""
        with self._lock:
            return self._ros_time_is_active

    def now(self) -> Time:
        """Return the current time."""
        with self._lock:
            if self._clock_type == ClockType.ROS_TIME and self._ros_time_is_active and self._ros_time_override is not None:
                return Time(nanoseconds=self._ros_time_override, clock_type=ClockType.ROS_TIME)
        
        if self._clock_type == ClockType.STEADY_TIME:
            # Use monotonic clock for steady time
            ns = time.monotonic_ns()
            return Time(nanoseconds=ns, clock_type=ClockType.STEADY_TIME)
        else:
            # System time or ROS time (when not overridden)
            ns = time.time_ns()
            return Time(nanoseconds=ns, clock_type=self._clock_type)

    def set_ros_time_override(self, time_point: Time):
        """Set ROS time override for simulation."""
        self._update_override(time_point.nanoseconds)

    def clear_ros_time_override(self):
        self._update_override(None)

    def _update_override(self, new_time):
        # Serialize updates, but allow callbacks to read the clock or unregister.
        with self._update_lock:
            with self._lock:
                old_time = self._ros_time_override
                if old_time is None and new_time is None:
                    return
                changed = old_time is None or new_time is None
                delta = 0 if changed else new_time - old_time
                change = ClockChange.ROS_TIME_NO_CHANGE
                if changed:
                    change = (ClockChange.ROS_TIME_ACTIVATED if new_time is not None
                              else ClockChange.ROS_TIME_DEACTIVATED)
                callbacks = []
                for cb in self._time_jump_callbacks:
                    if isinstance(cb, JumpHandle):
                        if cb.threshold.matches(delta, changed):
                            callbacks.append(cb)
                    elif not changed:
                        callbacks.append(cb)
            for cb in callbacks:
                if isinstance(cb, JumpHandle) and cb._pre_callback is not None:
                    cb._pre_callback()
            with self._lock:
                if changed and self.clock_type == ClockType.ROS_TIME:
                    self._clock_epoch += 1
                self._ros_time_override = new_time
                self._ros_time_is_active = new_time is not None
                self._time_update_condition.notify_all()
            # Once the new time is visible, every observer (including
            # sleeping timers) must see the update even if one handler fails.
            first_error = None
            for cb in callbacks:
                try:
                    if isinstance(cb, JumpHandle):
                        if cb._post_callback is not None:
                            cb._post_callback(TimeJump(change, Duration(nanoseconds=delta)))
                    else:
                        cb(delta)
                except (Exception, asyncio.CancelledError) as exc:
                    if first_error is None:
                        first_error = exc
            if first_error is not None:
                raise first_error

    def add_time_jump_callback(self, callback: Callable[[int], None] | JumpHandle):
        """Add a callback to be notified of time jumps (delta in nanoseconds)."""
        with self._lock:
            self._time_jump_callbacks.append(callback)

    def create_jump_callback(self, threshold: JumpThreshold, pre_callback=None, post_callback=None) -> JumpHandle:
        handle = JumpHandle(self, threshold, pre_callback=pre_callback, post_callback=post_callback)
        self.add_time_jump_callback(handle)
        return handle

    def remove_time_jump_callback(self, callback: Callable[[int], None] | JumpHandle):
        """Remove a time jump callback."""
        with self._lock:
            if callback in self._time_jump_callbacks:
                self._time_jump_callbacks.remove(callback)

    def sleep_until(self, until: Time, context: Optional[Context] = None) -> bool:
        """Wait on this clock until the target, shutdown, or a clock source change."""
        if until.clock_type != self.clock_type:
            raise ValueError("Target time uses a different clock type")
        context = self._context if context is None else context
        try:
            # Test the deadline and enter the wait under the same lock so a
            # simulated clock update cannot be missed between those steps.
            with self._time_update_condition:
                epoch = self._clock_epoch
                while context.ok() and epoch == self._clock_epoch:
                    remaining = until.nanoseconds - self.now().nanoseconds
                    if remaining <= 0:
                        return True
                    timeout = _SLEEP_CHECK_INTERVAL_SEC
                    if self.clock_type != ClockType.ROS_TIME or not self._ros_time_is_active:
                        timeout = min(timeout, remaining / 1_000_000_000)
                    self._time_update_condition.wait(timeout)
        except KeyboardInterrupt:
            return False
        return False

    def sleep_for(self, duration: Duration, context: Optional[Context] = None) -> bool:
        """Sleep relative to this clock, using the caller's context when supplied."""
        context = self._context if context is None else context
        if duration.nanoseconds <= 0:
            return context.ok()
        with self._time_update_condition:
            return self.sleep_until(self.now() + duration, context=context)
