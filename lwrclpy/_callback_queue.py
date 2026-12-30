import asyncio
import logging
import os
import queue
import threading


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
        self._bounded = int(maxsize) > 0
        self._queue = queue.Queue(maxsize=max(1, int(maxsize))) if self._bounded else queue.SimpleQueue()
        self._closed = False
        self._lock = threading.Lock()
        self._stop = object()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _put_locked(self, item):
        """Return the rejected or evicted entry, if any."""
        if self._closed:
            return item
        try:
            self._queue.put_nowait(item)
            return None
        except queue.Full:
            if item is not self._stop and self._drop_policy == "drop_newest":
                self._drop_count += 1
                return item
            try:
                dropped = self._queue.get_nowait()
                self._drop_count += 1
            except queue.Empty:
                dropped = None  # The consumer already made room.
            self._queue.put_nowait(item)
            return dropped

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
        for item in iter(self._queue.get, self._stop):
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
