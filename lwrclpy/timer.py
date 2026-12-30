import asyncio
import inspect
import logging
import threading
from typing import Optional, Callable

from ._async import run_coroutine
from .clock import Clock, ClockChange, ClockType, JumpThreshold, Time
from .duration import Duration


_logger = logging.getLogger(__name__)


class TimerInfo:
    """Scheduled and actual callback times, expressed in the timer's clock."""

    def __init__(self, *, expected_call_time: int = 0, actual_call_time: int = 0,
                 clock_type: ClockType = ClockType.SYSTEM_TIME):
        self._expected = Time(nanoseconds=expected_call_time, clock_type=clock_type)
        self._actual = Time(nanoseconds=actual_call_time, clock_type=clock_type)

    @property
    def expected_call_time(self) -> Time:
        return self._expected

    @property
    def actual_call_time(self) -> Time:
        return self._actual


def _timer_info_parameter(callback):
    """Keep ordinary defaults and captured arguments intact."""
    try:
        parameters = inspect.signature(callback).parameters.values()
    except (TypeError, ValueError):
        return None
    for param in parameters:
        annotation = param.annotation
        if annotation is TimerInfo or (
            isinstance(annotation, str)
            and annotation.strip("'\"") in ("TimerInfo", "rclpy.timer.TimerInfo", "lwrclpy.timer.TimerInfo")
        ):
            return param
    return None


class _TimerCall:
    """Identity keeps stale queue entries from consuming calls after reset."""

    __slots__ = ("timer",)

    def __init__(self, timer):
        self.timer = timer

    def _finish(self):
        timer = self.timer
        with timer._condition:
            if timer._pending is self:
                timer._pending = None
                # Skip an evicted tick or intervals missed by a slow callback.
                now = timer._now_ns()
                if now >= timer._next_t:
                    timer._advance(now)
                timer._condition.notify_all()

    _lwrclpy_on_dropped = _finish

    def __call__(self, _msg=None):
        timer = self.timer
        with timer._condition:
            if timer._pending is not self:
                return
            now = timer._now_ns()
            # Extending the period can postpone an already queued tick.
            if now < timer._next_t:
                timer._pending = None
                timer._condition.notify_all()
                return
            timer._last_call = now
            timer._call_count += 1
            expected = timer._next_t
            # The tick is consumed before user code queries the next deadline.
            timer._advance(now)
            callback, param = timer._callback_spec
        try:
            if callback is None:
                return
            if param is None:
                result = callback()
            else:
                info = TimerInfo(expected_call_time=expected, actual_call_time=now,
                                 clock_type=timer.clock.clock_type)
                if param.kind is inspect.Parameter.POSITIONAL_ONLY:
                    result = callback(info)
                else:
                    result = callback(**{param.name: info})
            if inspect.iscoroutine(result):
                run_coroutine(result)
        finally:
            self._finish()


class _RepeatingTimer:
    """Clock-driven timer with at most one outstanding executor callback."""

    def __init__(self, period_sec: float, callback: Callable, *, oneshot: bool = False,
                 enqueue_cb=None, clock: Optional[Clock] = None):
        self._period_ns = int(period_sec * 1_000_000_000)
        if self._period_ns <= 0:
            raise ValueError("Timer period must be at least one nanosecond")
        self.callback = callback
        self._oneshot = oneshot
        self._enqueue_cb = enqueue_cb
        self._thr: Optional[threading.Thread] = None
        self._condition = threading.Condition()
        self._clock = clock if clock is not None else Clock(clock_type=ClockType.STEADY_TIME)
        self._last_call = self._now_ns()
        self._next_t = self._last_call + self._period_ns
        self._call_count = 0
        self._pending = None
        self._canceled = True
        self._destroyed = False

        self._jump_handle = None
        if self.clock.clock_type == ClockType.ROS_TIME:
            self._jump_handle = self.clock.create_jump_callback(
                JumpThreshold(min_forward=Duration(nanoseconds=1), min_backward=Duration(nanoseconds=-1)),
                post_callback=self._clock_updated,
            )

    @property
    def clock(self):
        return self._clock

    @property
    def callback(self):
        return self._callback_spec[0]

    @callback.setter
    def callback(self, callback):
        # Inspect once per assignment, never on the timer's hot path.
        self._callback_spec = (callback, _timer_info_parameter(callback))

    def _now_ns(self):
        return self.clock.now().nanoseconds

    def _clock_updated(self, jump):
        with self._condition:
            if self._canceled:
                return
            now = self._now_ns()
            if jump.clock_change != ClockChange.ROS_TIME_NO_CHANGE or now < self._last_call:
                # The previous epoch's deadline is no longer meaningful.
                self._pending = None
                self._last_call = now
                self._next_t = now + self._period_ns
            elif self._pending is not None or now < self._next_t:
                # Most simulated clock updates need not wake the scheduler.
                return
            self._condition.notify_all()

    def start(self):
        with self._condition:
            if self._canceled:
                self.reset()

    def reset(self):
        """Invalidate stale queued work and restart from the current time."""
        with self._condition:
            if self._destroyed:
                raise RuntimeError("Cannot reset a destroyed timer")
            self._pending = None
            self._canceled = False
            self._last_call = self._now_ns()
            self._next_t = self._last_call + self._period_ns
            if self._thr is None:
                self._thr = threading.Thread(target=self._run, daemon=True)
                self._thr.start()
            self._condition.notify_all()

    def _run(self):
        while True:
            with self._condition:
                if self._canceled:
                    self._thr = None
                    return
                if self._pending is not None:
                    # Resume when the executor takes or drops the callback.
                    self._condition.wait()
                    continue
                remaining = self._next_t - self._now_ns()
                if remaining > 0:
                    # Paused simulated time does not advance with wall time.
                    simulated = self._jump_handle is not None and self.clock.ros_time_is_active
                    self._condition.wait(None if simulated else remaining / 1_000_000_000)
                    continue
                queued = _TimerCall(self)
                self._pending = queued
            try:
                if self._enqueue_cb is None:
                    queued()
                else:
                    self._enqueue_cb(queued, None)
            except (Exception, asyncio.CancelledError):
                queued._lwrclpy_on_dropped()
                _logger.exception("Timer callback failed")

    def _advance(self, now):
        if self._oneshot:
            self._canceled = True
        else:
            # Skip missed intervals without drifting from the original phase.
            elapsed = now - self._next_t
            self._next_t += (elapsed // self._period_ns + 1) * self._period_ns

    def destroy(self):
        """Stop permanently so a detached timer cannot restart its thread."""
        with self._condition:
            self._destroyed = True
        self.cancel()
        if self._jump_handle is not None:
            self._jump_handle.unregister()
            self._jump_handle = None

    def cancel(self):
        with self._condition:
            self._canceled = True
            self._pending = None
            self._condition.notify_all()
            thread = self._thr
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1)

    def is_canceled(self) -> bool:
        with self._condition:
            return self._canceled

    def is_ready(self) -> bool:
        with self._condition:
            return not self._canceled and self._now_ns() >= self._next_t

    def time_until_next_call(self) -> Optional[int]:
        """Return nanoseconds until the next call, or None when canceled."""
        with self._condition:
            if self._canceled:
                return None
            return self._next_t - self._now_ns()

    def time_since_last_call(self) -> int:
        """Return nanoseconds since the last call or reset."""
        with self._condition:
            return self._now_ns() - self._last_call

    @property
    def timer_period_ns(self) -> int:
        with self._condition:
            return self._period_ns

    @timer_period_ns.setter
    def timer_period_ns(self, value: int):
        period = int(value)
        if period <= 0:
            raise ValueError("Timer period must be positive")
        with self._condition:
            self._next_t += period - self._period_ns
            self._period_ns = period
            self._condition.notify_all()

    @property
    def call_count(self) -> int:
        with self._condition:
            return self._call_count


def create_timer(period_sec: float, callback: Callable, *, oneshot: bool = False,
                 enqueue_cb=None, autostart: bool = True, clock: Optional[Clock] = None) -> _RepeatingTimer:
    """Create a timer with a period in seconds. Use reset() to start a paused timer."""
    timer = _RepeatingTimer(period_sec, callback, oneshot=oneshot, enqueue_cb=enqueue_cb, clock=clock)
    if autostart:
        timer.start()
    return timer


Timer = _RepeatingTimer
