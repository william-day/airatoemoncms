"""Uploads to each destination in the background.

Each destination has its own Uploader, so a slow server delays neither reading the
heatpump nor uploads to the other destinations.
"""
import collections
import logging
import threading
import time

from emoncms import post_reading, select_values
from upload_queue import STORAGE_ERRORS, UploadQueue, make_queue_names, open_database

logger = logging.getLogger(__name__)

MAX_WAITING = 360  # an hour of readings at the default scan interval
SLOW_AT = 6        # report a slow server when this many readings are waiting

# Seconds for uploads to finish when stopping. Docker allows 20 for everything.
STOP_SENDING_AFTER = 2
STOP_WAITING_AFTER = 5


class Uploader:
    """The background thread of one destination.

    With a queue_path, readings wait their turn and failed ones are stored to be sent
    again. Without it only the newest reading waits, because it is posted without a
    timestamp and would be recorded at the wrong time.
    """

    def __init__(self, destination, export_rules, queue_name, queue_path=None):
        self._destination = destination
        self._export_rules = export_rules
        self._queue_name = queue_name
        self._queue_path = queue_path
        self._queue = None
        self._waiting = collections.deque()
        self._current = None
        self._stop_at = None
        self._reported_slow = False
        self._changed = threading.Condition()
        self._thread = threading.Thread(target=self._run, name=f'upload {queue_name}', daemon=True)
        self._thread.start()

    def submit(self, timestamp, state):
        """Hand over a reading. Returns immediately."""
        reading = (int(timestamp), select_values(state, self._export_rules))
        with self._changed:
            if len(self._waiting) >= (MAX_WAITING if self._queue_path else 1):
                self._waiting.popleft()
            self._waiting.append(reading)
            waiting = len(self._waiting)
            newly_slow = waiting >= SLOW_AT and not self._reported_slow
            self._reported_slow = self._reported_slow or newly_slow
            self._changed.notify_all()
        if newly_slow:
            logger.warning(f"Uploads to {self._destination['url']} are slow: {waiting} readings are waiting")

    def wait_until_idle(self, timeout):
        with self._changed:
            return self._changed.wait_for(lambda: not self._waiting and self._current is None, timeout)

    def request_stop(self, seconds):
        """Finish what is waiting, but start nothing new after this many seconds."""
        with self._changed:
            self._stop_at = time.monotonic() + seconds
            self._changed.notify_all()

    def finish(self, timeout):
        """Wait for the thread to stop, then store the readings it did not get to."""
        self._thread.join(timeout)
        with self._changed:
            unsent = list(self._waiting)
            self._waiting.clear()
            if self._current is not None:
                # Still being sent. It may arrive twice, which is harmless.
                unsent.insert(0, self._current)
        if not unsent or not self._queue_path:
            return
        try:
            queue = UploadQueue(self._queue_path, self._queue_name, self._destination)
            for timestamp, values in unsent:
                queue.store(timestamp, values)
            queue.close()
        except STORAGE_ERRORS as e:
            logger.error(f"Could not keep unsent readings: {e!r}")

    def _run(self):
        while (reading := self._next_reading()) is not None:
            try:
                self._send(*reading)
            except Exception as e:
                logger.error(f"Failed to upload to Emoncms destination {self._destination['url']}: {e}")

    def _next_reading(self):
        with self._changed:
            self._current = None
            if not self._waiting:
                self._reported_slow = False
            self._changed.notify_all()
            self._changed.wait_for(lambda: self._waiting or self._stop_at is not None)
            if not self._waiting or (self._stop_at is not None and time.monotonic() >= self._stop_at):
                return None
            self._current = self._waiting.popleft()
            return self._current

    def _send(self, timestamp, values):
        if not values:
            return
        if not self._queue_path:
            post_reading(self._destination, values)
            return
        try:
            if self._queue is None:
                # Opened here because SQLite connections belong to one thread
                self._queue = UploadQueue(self._queue_path, self._queue_name, self._destination)
            self._queue.upload(timestamp, values)
        except STORAGE_ERRORS as e:
            # Trouble with the file must never stop live data
            logger.error(f"Upload queue problem, sending without it: {e!r}")
            post_reading(self._destination, values, timestamp)


def start_uploaders(config, queue_path):
    """Start one uploader per destination."""
    if config['settings'].get('retry_failed_uploads') is True:
        try:
            # Create the file once, before several threads open it
            open_database(queue_path).close()
            logger.info("Failed uploads will be kept and sent again")
        except STORAGE_ERRORS as e:
            logger.error(f"Upload retry is off, could not open {queue_path}: {e!r}")
            queue_path = None
    else:
        queue_path = None
    destinations = config['destination']
    return [Uploader(destination, config['export_rules'][destination['export_rule']], queue_name, queue_path)
            for destination, queue_name in zip(destinations, make_queue_names(destinations))]


def stop_uploaders(uploaders):
    """Give uploads a moment to finish, all at the same time."""
    for uploader in uploaders:
        uploader.request_stop(STOP_SENDING_AFTER)
    deadline = time.monotonic() + STOP_WAITING_AFTER
    for uploader in uploaders:
        uploader.finish(max(0, deadline - time.monotonic()))
