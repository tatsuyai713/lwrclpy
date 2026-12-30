import asyncio
import logging
import os
import queue
import threading
from collections import deque


_logger = logging.getLogger(__name__)


class CallbackQueue:
    def __init__(self, maxsize: int | None = None, *, drop_policy: str | None = None):
        if maxsize is None:
            try:
                maxsize = int(os.environ.get("LWRCLPY_CALLBACK_QUEUE_MAXSIZE", "0"))
            except Exception:
                maxsize = 0
        self._drop_policy = drop_policy or os.environ.get("LWRCLPY_CALLBACK_QUEUE_DROP_POLICY", "drop_oldest")
        self._drop_count = 0
        self._maxsize = max(0, int(maxsize))
        self._closed = False
        self._lock = threading.Lock()
        if self._maxsize:
            self._queue = deque()
            self._ready = threading.Condition(self._lock)
        else:
            self._queue = queue.SimpleQueue()
        self._stop = object()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _put_locked(self, item):
        """Return the rejected or evicted entry, if any."""
        if self._closed:
            return item
        if not self._maxsize:
            self._queue.put(item)
            return None
        # Use the same lock for checking capacity, eviction and consumption.
        # A consumer cannot remove an item between the full check and a drop.
        dropped = None
        if len(self._queue) >= self._maxsize:
            self._drop_count += 1
            if item is not self._stop and self._drop_policy == "drop_newest":
                return item
            dropped = self._queue.popleft()
        self._queue.append(item)
        if len(self._queue) == 1:
            self._ready.notify()
        return dropped

    def _get_bounded(self):
        with self._ready:
            while not self._queue:
                self._ready.wait()
            return self._queue.popleft()

    @staticmethod
    def _notify_dropped(item):
        # Drop hooks can release DDS loans or re-enter the queue.
        if item is not None:
            hook = getattr(item[0], "_lwrclpy_on_dropped", None)
            if callable(hook):
                try:
                    hook()
                except (Exception, asyncio.CancelledError):
                    _logger.exception("Callback queue drop hook failed")

    def enqueue(self, callback, msg):
        with self._lock:
            dropped = self._put_locked((callback, msg))
        self._notify_dropped(dropped)

    def close(self):
        with self._lock:
            if self._closed:
                return
            dropped = self._put_locked(self._stop)
            self._closed = True
        self._notify_dropped(dropped)
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=0.2)

    def _run(self):
        get = self._get_bounded if self._maxsize else self._queue.get
        for item in iter(get, self._stop):
            callback, msg = item
            try:
                if msg is None:
                    callback()
                else:
                    callback(msg)
            except (Exception, asyncio.CancelledError):
                _logger.exception("Unhandled exception in callback queue")
            finally:
                # Do not keep the last message alive while blocked on get().
                del item, callback, msg

    @property
    def drop_count(self) -> int:
        with self._lock:
            return self._drop_count
