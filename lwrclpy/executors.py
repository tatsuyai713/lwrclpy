import asyncio
import functools
import inspect
import logging
import multiprocessing
import threading
import time
import traceback
from typing import Iterable, Optional, List
from collections import deque
from ._async import run_coroutine
from .context import get_default_context
from .future import Future


_logger = logging.getLogger(__name__)


class _ExecutorWakeEvent:
    """Event-like wake primitive that lets workers wait for a new wake."""

    def __init__(self):
        self._condition = threading.Condition()
        self._generation = 0
        self._filtered_waiters = 0

    def set(self, *, broadcast=False):
        with self._condition:
            self._generation += 1
            # A queued node callback or task can only be taken once. Waking
            # every worker would make each one rescan all nodes for that item.
            # A waiter restricted to other nodes cannot handle this callback.
            if broadcast or self._filtered_waiters:
                self._condition.notify_all()
            else:
                self._condition.notify()

    def clear(self):
        # Kept for Event API compatibility.  Wakes are generation based, so
        # there is no sticky state to clear.
        return None

    def generation(self) -> int:
        with self._condition:
            return self._generation

    def wait(self, timeout: Optional[float] = None, *, since: Optional[int] = None,
             filtered: bool = False) -> bool:
        with self._condition:
            if since is None:
                since = self._generation
            if self._generation != since:
                return True
            if filtered:
                self._filtered_waiters += 1
            try:
                self._condition.wait(timeout)
            finally:
                if filtered:
                    self._filtered_waiters -= 1
            return self._generation != since


class ExternalShutdownException(RuntimeError):
    """Raised when spin exits because the context was shutdown externally."""


class Executor:
    """Base executor compatible with rclpy's Executor surface.

    Thread-safe implementation with proper locking for concurrent access.
    """

    def __init__(self, *, context=None):
        self.context = get_default_context() if context is None else context
        self._nodes: List = []
        self._nodes_lock = threading.RLock()
        self._stopped = False
        self._stopped_lock = threading.Lock()
        self._wake_event = _ExecutorWakeEvent()
        self._shutdown_event = threading.Event()
        self._task_queue = deque()
        self._task_queue_lock = threading.Lock()

    def _context_ok(self):
        return self.context.ok()

    def add_node(self, node) -> bool:
        with self._nodes_lock:
            if node not in self._nodes:
                self._nodes.append(node)
                # Give the node a reference to our wake event so that
                # _enqueue_callback can wake us immediately.  Do not steal the
                # wake event from another executor already spinning this node
                # (e.g. a throwaway executor made by module-level spin_once).
                if getattr(node, "_executor_wake_event", None) is None:
                    node._executor_wake_event = self._wake_event
                self.wake()
                return True
            return False

    def remove_node(self, node):
        with self._nodes_lock:
            if node in self._nodes:
                self._nodes.remove(node)
                if getattr(node, "_executor_wake_event", None) is self._wake_event:
                    node._executor_wake_event = None
                self.wake()

    def get_nodes(self) -> List:
        """Return a copy of the nodes list (thread-safe)."""
        with self._nodes_lock:
            return list(self._nodes)

    def spin(self):
        try:
            while self._context_ok() and not self._is_stopped():
                self._spin_once_impl()
        except KeyboardInterrupt:
            pass  # Graceful shutdown on SIGINT
        # Gracefully exit when shutdown() was called; do not raise.

    def spin_once(self, timeout_sec: Optional[float] = None):
        self._spin_once_impl(timeout_sec)

    def _spin_once_impl(self, timeout_sec: Optional[float] = None, *, condition=None) -> bool:
        try:
            handler, _entity, _node = self.wait_for_ready_callbacks(timeout_sec=timeout_sec, condition=condition)
        except StopIteration:
            return False
        try:
            handler()
        except Exception:
            _logger.exception("Unhandled exception while executing callback")
        return True

    def spin_some(self, timeout_sec: Optional[float] = None):
        self._spin_some_impl(timeout_sec)

    def _spin_some_impl(self, timeout_sec: Optional[float] = None) -> bool:
        if not self._context_ok() or self._is_stopped():
            return False
        return self._process_all_ready(self.get_nodes())

    def shutdown(self, timeout_sec: Optional[float] = None):
        with self._stopped_lock:
            self._stopped = True
        self.wake()
        self._shutdown_event.set()
        with self._task_queue_lock:
            queued_tasks = list(self._task_queue)
            self._task_queue.clear()
        for _cb, _msg, _node, future in queued_tasks:
            if future is not None and not future.done():
                future.cancel()
        # Disconnect our wake event from nodes (leave other executors' intact)
        with self._nodes_lock:
            for node in self._nodes:
                if getattr(node, "_executor_wake_event", None) is self._wake_event:
                    node._executor_wake_event = None

        return True

    def _is_stopped(self) -> bool:
        with self._stopped_lock:
            return self._stopped

    def wake(self):
        """Wake all waiters on topology, future, or shutdown changes."""
        self._wake_event.set(broadcast=True)

    def create_task(self, callback, *args, **kwargs):
        """Queue a callback for executor execution and return a Future.

        Returns an lwrclpy Future (rclpy.task.Future compatible) so it works
        with spin_until_future_complete, add_done_callback, and await.
        """
        task = functools.partial(callback, *args, **kwargs)
        future = Future()
        if self._is_stopped():
            future.cancel()
            return future
        with self._task_queue_lock:
            if self._is_stopped():
                future.cancel()
                return future
            self._task_queue.append((task, None, None, future))
        self._wake_event.set()
        return future

    def _pop_executor_task(self):
        with self._task_queue_lock:
            try:
                return self._task_queue.popleft()
            except IndexError:
                return None

    def wait_for_ready_callbacks(self, timeout_sec=None, nodes=None, *, condition=None):
        deadline = _deadline(timeout_sec)
        while self._context_ok() and not self._is_stopped():
            # Observe the generation before scanning *both* queues. A wake
            # during the scan then causes an immediate rescan, even if a new
            # node or task arrived between the scan and the wait.
            generation = self._wake_event.generation()
            if condition is not None and condition():
                break
            task = self._pop_executor_task()
            if task:
                cb, msg, node, future = task
                return (lambda: _execute_callback(cb, msg, future=future), None, node)
            for node in self.get_nodes() if nodes is None else nodes:
                item = node._pop_callback()
                if item:
                    cb, msg, entity, group = _normalize_node_callback_item(item)
                    return (lambda: _execute_callback(
                        cb, msg, node=node, entity=entity, group=group), entity, node)
            # The global context has no shutdown event, so check it periodically.
            remaining = 0.05 if deadline is None else deadline - time.monotonic()
            if remaining <= 0 or self._is_stopped():
                break
            self._wake_event.wait(min(remaining, 0.05), since=generation, filtered=nodes is not None)
        raise StopIteration()

    def spin_once_until_future_complete(self, future, timeout_sec=None):
        self._wait_for_future(future, timeout_sec, once=True)

    def spin_until_future_complete(self, future, timeout_sec=None):
        self._wait_for_future(future, timeout_sec, once=False)

    def _wait_for_future(self, future, timeout_sec, *, once):
        deadline = _deadline(timeout_sec)

        def wake_on_done(_):
            self.wake()

        future.add_done_callback(wake_on_done)
        try:
            while self._context_ok() and not self._is_stopped() and not future.done():
                remaining = None if deadline is None else max(0, deadline - time.monotonic())
                self._spin_once_impl(remaining, condition=future.done)
                if once or (deadline is not None and time.monotonic() >= deadline):
                    break
        finally:
            remove = getattr(future, "remove_done_callback", None)
            if remove is not None:
                remove(wake_on_done)

    def _process_all_ready(self, nodes: Iterable):
        ran = False
        with self._task_queue_lock:
            count = len(self._task_queue)
        for _ in range(count):
            task = self._pop_executor_task()
            if task is None:
                break
            cb, msg, _, future = task
            _execute_callback(cb, msg, future=future)
            ran = True
        for node in list(nodes):
            while True:
                try:
                    item = node._pop_callback()
                except Exception:
                    item = None
                if not item:
                    break
                cb, msg, entity, group = _normalize_node_callback_item(item)
                _execute_callback(cb, msg, node=node, entity=entity, group=group)
                ran = True
        return ran


class SingleThreadedExecutor(Executor):
    """Runs callbacks sequentially in the calling thread."""


class MultiThreadedExecutor(Executor):
    """Processes callbacks concurrently on worker threads."""

    def __init__(
        self,
        num_threads: Optional[int] = None,
        *,
        context=None,
    ):
        super().__init__(context=context)
        self._threads: List[threading.Thread] = []
        self._num_threads = num_threads
        self._threads_lock = threading.Lock()

    def spin(self):
        if self._is_stopped():
            return
        with self._threads_lock:
            # rclpy defaults to the CPU count; sizing by node count would give
            # a single thread for the common one-node case and deadlock
            # nested-callback patterns that rely on parallel workers.
            try:
                default_threads = multiprocessing.cpu_count()
            except Exception:
                default_threads = 2
            thread_count = self._num_threads or max(2, default_threads)
            if thread_count <= 0:
                thread_count = 1
            for _ in range(thread_count):
                t = threading.Thread(target=self._worker, daemon=True)
                t.start()
                self._threads.append(t)
        try:
            while self._context_ok() and not self._is_stopped():
                # Workers own callback processing and the work wake event.
                # The spin thread only waits for shutdown/external shutdown.
                self._shutdown_event.wait(timeout=0.5)
            if not self._context_ok() and not self._is_stopped():
                raise ExternalShutdownException()
        except KeyboardInterrupt:
            pass  # Graceful shutdown on SIGINT
        finally:
            self.shutdown()

    def _worker(self):
        while self._context_ok() and not self._is_stopped():
            self._spin_once_impl()

    def shutdown(self, timeout_sec: Optional[float] = None, *, wait_for_threads=True):
        deadline = _deadline(timeout_sec)
        super().shutdown(timeout_sec)
        with self._threads_lock:
            threads = list(self._threads)
        # A worker cannot join itself. Leave joining to spin's finally block
        # when the callback itself is initiating shutdown.
        if wait_for_threads and threading.current_thread() not in threads:
            for thread in threads:
                remaining = None if deadline is None else max(0, deadline - time.monotonic())
                thread.join(timeout=remaining)
        with self._threads_lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            return not self._threads


def _deadline(timeout_sec):
    if timeout_sec is None or timeout_sec < 0:
        return None
    return time.monotonic() + timeout_sec


def spin(node, executor: Optional[Executor] = None):
    if executor is None:
        executor = SingleThreadedExecutor(context=getattr(node, "context", None))
        executor.add_node(node)
        try:
            executor.spin()
        except KeyboardInterrupt:
            pass  # Graceful shutdown on SIGINT
        finally:
            executor.remove_node(node)
            executor.shutdown()
    else:
        added = executor.add_node(node)
        try:
            executor.spin()
        except KeyboardInterrupt:
            pass  # Graceful shutdown on SIGINT
        finally:
            if added:
                executor.remove_node(node)


def spin_once(node, timeout_sec: Optional[float] = None, *, executor: Optional[Executor] = None):
    exec_obj = executor if executor is not None else SingleThreadedExecutor(context=getattr(node, "context", None))
    added = exec_obj.add_node(node)
    try:
        exec_obj.spin_once(timeout_sec)
    finally:
        if added:
            exec_obj.remove_node(node)
        if executor is None:
            exec_obj.shutdown()


def spin_some(node, timeout_sec: Optional[float] = None):
    exec_obj = SingleThreadedExecutor(context=getattr(node, "context", None))
    added = False
    try:
        if node not in exec_obj.get_nodes():
            exec_obj.add_node(node)
            added = True
        deadline = None
        if timeout_sec is not None and timeout_sec > 0:
            deadline = time.monotonic() + timeout_sec
        while True:
            remaining = 0.0
            if deadline is not None:
                remaining = max(0.0, deadline - time.monotonic())
                if remaining <= 0:
                    break
            ran = exec_obj._spin_once_impl(remaining if deadline is not None else 0.0)
            if not ran:
                return
    finally:
        if added:
            exec_obj.remove_node(node)
        exec_obj.shutdown()


def spin_until_future_complete(node, future, timeout_sec: Optional[float] = None, *, executor: Optional[Executor] = None):
    own_executor = executor is None
    exec_obj = SingleThreadedExecutor(context=getattr(node, "context", None)) if own_executor else executor
    added = exec_obj.add_node(node)
    try:
        exec_obj.spin_until_future_complete(future, timeout_sec)
        return future.done()
    except KeyboardInterrupt:
        return False  # Graceful shutdown on SIGINT
    finally:
        if added:
            exec_obj.remove_node(node)
        if own_executor:
            exec_obj.shutdown()


def _run_callbacks_for_node(node):
    try:
        callbacks = node._drain_callbacks()
    except Exception:
        callbacks = []
    for item in callbacks:
        cb, msg, entity, group = _normalize_node_callback_item(item)
        _execute_callback(cb, msg, node=node, entity=entity, group=group)
    return bool(callbacks)


def _normalize_node_callback_item(item):
    if len(item) == 4:
        return item
    if len(item) == 3:
        cb, msg, entity = item
        return cb, msg, entity, None
    cb, msg = item
    return cb, msg, None, None


def _execute_callback(cb, msg, future=None, *, node=None, entity=None, group=None):
    if future is not None and future.cancelled():
        return None
    try:
        try:
            result = _invoke_callback(cb, msg)
        except (Exception, asyncio.CancelledError) as exc:
            if future is not None and not future.done():
                future.set_exception(exc)
            else:
                traceback.print_exception(type(exc), exc, exc.__traceback__)
            return None
        if future is not None and not future.done():
            future.set_result(result)
        return result
    finally:
        if node is not None and entity is not None and group is not None:
            end_callback = getattr(node, "_end_callback_execution", None)
            if callable(end_callback):
                end_callback(entity, group)


def _invoke_callback(cb, msg):
    result = cb(msg) if msg is not None else cb()
    if inspect.iscoroutine(result):
        return run_coroutine(result)
    return result
