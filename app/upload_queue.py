"""Keeps readings that could not be uploaded and sends them again later.

Each reading keeps its original timestamp. While there is a backlog, readings are
sent oldest first, because Emoncms kWh totals depend on readings arriving in time
order. Repeating a timestamp is safe: Emoncms adds no energy for it.
"""
import json
import logging
import os
import shutil
import sqlite3
import time
import zlib

from emoncms import Rejected, RetryLater, post_reading

logger = logging.getLogger(__name__)

MAX_AGE = 31 * 24 * 3600        # seconds
MIN_FREE_BYTES = 500 * 1000**2  # leave room on the SD card
MAX_PER_SCAN = 10               # stored readings sent per scan
MAX_SECONDS_PER_SCAN = 3        # stop sending the backlog after this long
WARN_INTERVAL = 3600            # seconds between repeats of the same warning

# What can go wrong with the file, as opposed to the upload
STORAGE_ERRORS = (sqlite3.Error, zlib.error, OSError, ValueError)


class UploadQueue:
    """The stored readings of one destination. All destinations share one file."""

    def __init__(self, path, queue_name, destination):
        self._directory = os.path.dirname(path) or '.'
        self._name = queue_name
        self._destination = destination
        self._last_warning = {}
        self._db = open_database(path)

    def close(self):
        self._db.close()

    def __len__(self):
        return self._db.execute('SELECT COUNT(*) FROM readings WHERE dest=?', (self._name,)).fetchone()[0]

    def upload(self, timestamp, values):
        """Send part of any backlog, then this reading. Raises if an upload failed."""
        try:
            up_to_date = self._send_backlog()
            if up_to_date:
                post_reading(self._destination, values, timestamp)
        except RetryLater:
            self.store(timestamp, values)
            raise
        if not up_to_date:
            # Older readings are still waiting, so this one has to queue behind them
            self.store(timestamp, values)

    def store(self, timestamp, values):
        """Keep a reading to be sent later."""
        with self._db:
            expired = self._db.execute('DELETE FROM readings WHERE dest=? AND time<?',
                                       (self._name, timestamp - MAX_AGE)).rowcount
            if expired:
                self._warn('expired', f"Upload queue: dropping readings older than 31 days for {self._name}")
            if shutil.disk_usage(self._directory).free < MIN_FREE_BYTES:
                self._warn('disk', "Upload queue: low disk space - failed readings are not being kept")
                return
            self._db.execute('INSERT INTO readings (dest, time, data) VALUES (?, ?, ?)',
                             (self._name, timestamp, zlib.compress(json.dumps(values).encode())))

    def _send_backlog(self):
        """Send the oldest readings first. Returns True if none are left."""
        rows = self._db.execute('SELECT id, time, data FROM readings WHERE dest=? ORDER BY time, id LIMIT ?',
                                (self._name, MAX_PER_SCAN + 1)).fetchall()
        if not rows:
            return True
        started = time.monotonic()
        finished_ids = []
        try:
            for row_id, timestamp, data in rows[:MAX_PER_SCAN]:
                if time.monotonic() - started > MAX_SECONDS_PER_SCAN:
                    break
                try:
                    post_reading(self._destination, json.loads(zlib.decompress(data)), timestamp)
                except Rejected as e:
                    logger.error(f"Upload queue: dropping one rejected reading for {self._name}: {e}")
                finished_ids.append(row_id)
        finally:
            with self._db:
                self._db.executemany('DELETE FROM readings WHERE id=?', [(i,) for i in finished_ids])
        if len(finished_ids) < len(rows):
            return False
        logger.warning(f"Upload queue: backlog cleared for {self._name}")
        return True

    def _warn(self, kind, message):
        now = time.monotonic()
        if now - self._last_warning.get(kind, -WARN_INTERVAL) >= WARN_INTERVAL:
            self._last_warning[kind] = now
            logger.warning(message)


def open_database(path):
    db = sqlite3.connect(path, timeout=2)
    # Fewer writes to the SD card. A power cut may lose the last few entries.
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA synchronous=NORMAL')
    # "dest" holds the queue name
    db.execute('CREATE TABLE IF NOT EXISTS readings ('
               'id INTEGER PRIMARY KEY, dest TEXT NOT NULL, time INTEGER NOT NULL, data BLOB NOT NULL)')
    db.execute('CREATE INDEX IF NOT EXISTS by_dest ON readings (dest, time, id)')
    db.commit()
    return db


def make_queue_names(destinations):
    """One stable name per destination, without the API key.

    Stored readings are found by this name, so changing it would strand them.
    """
    names = []
    for destination in destinations:
        name = original = f"{destination['url']} [{destination['group']}]"
        number = 2
        while name in names:
            name = f'{original} #{number}'
            number += 1
        names.append(name)
    return names
