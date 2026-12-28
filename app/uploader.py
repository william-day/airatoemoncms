"""Uploads to one destination in the background.

Each destination has its own Uploader, so a slow server delays neither reading the
heatpump nor uploads to the other destinations.
"""
import collections
import logging
import threading
import time

logger = logging.getLogger(__name__)

MAX_WAITING = 360  # an hour of readings at the default scan interval
SLOW_AT = 6        # report a slow server when this many readings are waiting


class Uploader:
    def __init__(self, name, open_sender, keep_all):
        """open_sender() is called in the background thread and returns send(timestamp, state).

        With keep_all, readings wait their turn. Without it only the newest one waits,
        because it is uploaded without a time and would be recorded too late.
        """
        self.name = name
        self._open_sender = open_sender
        self._keep_all = keep_all
        self._limit = MAX_WAITING if keep_all else 1
        self._waiting = collections.deque()
        self._current = None
        self._stop_at = None
        self._reported = False
        self._changed = threading.Condition()
        self._thread = threading.Thread(target=self._run, name=f'upload {name}', daemon=True)
        self._thread.start()

    def submit(self, timestamp, state):
        with self._changed:
            if len(self._waiting) >= self._limit:
                self._waiting.popleft()
            self._waiting.append((timestamp, state))
            waiting = len(self._waiting)
            report = waiting >= SLOW_AT and not self._reported
            self._reported = self._reported or report
            self._changed.notify_all()
        if report:
            logger.warning(f"Uploads to {self.name} are slow: {waiting} readings are waiting")

    def wait_until_idle(self, timeout):
        with self._changed:
            return self._changed.wait_for(lambda: not self._waiting and self._current is None, timeout)

    def request_stop(self, seconds):
        """Finish what is waiting, but start nothing new after this many seconds."""
        with self._changed:
            self._stop_at = time.monotonic() + seconds
            self._changed.notify_all()

    def join(self, timeout):
        """Returns the readings that were not sent, or possibly not sent."""
        self._thread.join(timeout)
        with self._changed:
            left = list(self._waiting)
            self._waiting.clear()
            if self._current is not None:
                left.insert(0, self._current)
        return left if self._keep_all else []

    def _next(self):
        with self._changed:
            self._current = None
            if not self._waiting:
                self._reported = False
            self._changed.notify_all()
            self._changed.wait_for(lambda: self._waiting or self._stop_at is not None)
            if not self._waiting or (self._stop_at is not None and time.monotonic() >= self._stop_at):
                return None
            self._current = self._waiting.popleft()
            return self._current

    def _run(self):
        send = None
        while (item := self._next()) is not None:
            try:
                if send is None:
                    send = self._open_sender()
                send(*item)
            except Exception as e:
                logger.error(f"Failed to upload to EmonCMS destination {self.name} with exception: {e}")
