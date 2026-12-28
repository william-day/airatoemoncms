"""Keeps readings that could not be uploaded and sends them again later.

Each reading keeps its original timestamp. While a destination has a backlog,
its readings are sent oldest first, because Emoncms kWh totals depend on
readings arriving in time order. Repeating a timestamp is safe: Emoncms adds
no energy for it.
"""
import json
import logging
import math
import os
import shutil
import sqlite3
import time
import zlib

import requests

logger = logging.getLogger(__name__)

MAX_AGE = 31 * 24 * 3600        # seconds
MIN_FREE_BYTES = 500 * 1000**2  # leave room on the SD card
MAX_BATCH = 100                 # queued readings per request
WARN_INTERVAL = 3600            # seconds between repeats of the same warning


class RetryLater(Exception):
    """The server could not be reached or had a temporary problem."""


class NotAuthorised(Exception):
    """The API key was refused. The readings themselves may be fine."""


class Rejected(Exception):
    """The server will never accept this data."""


def post(url, data, timeout):
    try:
        response = requests.post(url, data=data, timeout=timeout)
    except requests.exceptions.RequestException as e:
        raise RetryLater(f"Exception: {e}")
    status, text = response.status_code, response.text.strip()
    detail = f"Response code: {status} Text: {text[:200]}"
    if status in (401, 403):
        raise NotAuthorised(detail)
    if status in (408, 429) or status >= 500:
        raise RetryLater(detail)
    # input/post reports bad data with status 200, so the text matters too
    if status != 200 or text.strip('"') != 'ok':
        raise Rejected(detail)


class UploadQueue:
    def __init__(self, path):
        self._directory = os.path.dirname(path) or '.'
        self._last_warning = {}
        self._batch = {}
        self._db = sqlite3.connect(path, timeout=2)
        # Fewer writes to the SD card. A power cut may lose the last few entries.
        self._db.execute('PRAGMA journal_mode=WAL')
        self._db.execute('PRAGMA synchronous=NORMAL')
        self._db.execute('CREATE TABLE IF NOT EXISTS readings ('
                         'id INTEGER PRIMARY KEY, dest TEXT NOT NULL, time INTEGER NOT NULL, data BLOB NOT NULL)')
        self._db.execute('CREATE INDEX IF NOT EXISTS by_dest ON readings (dest, time, id)')
        self._db.commit()

    def close(self):
        self._db.close()

    def _warn(self, kind, message):
        now = time.monotonic()
        if now - self._last_warning.get(kind, -WARN_INTERVAL) >= WARN_INTERVAL:
            self._last_warning[kind] = now
            logger.warning(message)

    def count(self, dest):
        return self._db.execute('SELECT COUNT(*) FROM readings WHERE dest=?', (dest,)).fetchone()[0]

    def _has_backlog(self, dest):
        return self._db.execute('SELECT 1 FROM readings WHERE dest=? LIMIT 1', (dest,)).fetchone() is not None

    def _add(self, dest, timestamp, values):
        with self._db:
            dropped = self._db.execute('DELETE FROM readings WHERE dest=? AND time<?',
                                       (dest, timestamp - MAX_AGE)).rowcount
            if dropped:
                self._warn(('old', dest), f"Upload queue: dropping readings older than 31 days for {dest}")
            if shutil.disk_usage(self._directory).free < MIN_FREE_BYTES:
                self._warn('disk', "Upload queue: low disk space - failed readings are not being kept")
                return
            self._db.execute('INSERT INTO readings (dest, time, data) VALUES (?, ?, ?)',
                             (dest, timestamp, zlib.compress(json.dumps(values).encode())))

    def _delete(self, ids):
        with self._db:
            self._db.executemany('DELETE FROM readings WHERE id=?', [(i,) for i in ids])

    def upload(self, dest, destination, timestamp, values):
        """Send this reading, plus part of any backlog. Raises if the upload failed."""
        timestamp = int(timestamp)
        # NaN and infinity are not valid JSON and would get a whole batch rejected
        values = {k: v for k, v in values.items() if math.isfinite(v)}
        if not values:
            return
        if self._has_backlog(dest):
            self._upload_backlog(dest, destination, timestamp, values)
            return
        try:
            post(destination['url'], {
                'node': destination['group'],
                'data': json.dumps(values),
                'time': timestamp,
                'apikey': destination['api_key'],
            }, destination.get('timeout', 5))
        except RetryLater:
            self._add(dest, timestamp, values)
            raise

    def _upload_backlog(self, dest, destination, timestamp, values):
        batch = self._batch.get(dest, MAX_BATCH)
        rows = self._db.execute('SELECT id, time, data FROM readings WHERE dest=? ORDER BY time, id LIMIT ?',
                                (dest, batch + 1)).fetchall()
        # The current reading may only go along if nothing older is left
        # behind. A batch of one is sent alone, so a rejection points at that reading.
        everything = len(rows) <= batch and batch > 1
        rows = rows[:batch]
        if not everything:
            self._add(dest, timestamp, values)

        node = destination['group']
        items = [[row[1] - timestamp, node, json.loads(zlib.decompress(row[2]))] for row in rows]
        if everything:
            items.append([0, node, values])
        try:
            post(bulk_url(destination['url']), {
                'data': json.dumps(items),
                'time': timestamp,
                'apikey': destination['api_key'],
            }, destination.get('timeout', 5))
        except RetryLater:
            # Perhaps the batch is too big for a slow server, so try a smaller one
            self._batch[dest] = max(1, batch // 2)
            if everything:
                self._add(dest, timestamp, values)
            raise
        except Rejected as e:
            if everything:
                self._add(dest, timestamp, values)
            if batch > 1:
                # Narrow it down, so one bad reading does not cost the good ones
                self._batch[dest] = max(1, batch // 2)
            else:
                logger.error(f"Upload queue: dropping one rejected reading for {dest}: {e}")
                self._delete([rows[0][0]])
            raise

        self._delete([row[0] for row in rows])
        self._batch[dest] = min(MAX_BATCH, batch * 2)
        if everything:
            logger.warning(f"Upload queue: backlog cleared for {dest}")


def bulk_url(url):
    base, separator, tail = url.rpartition('/input/post')
    if not separator:
        raise ValueError(f"Cannot work out the bulk upload address from {url}")
    return base + '/input/bulk' + tail


def queue_names(destinations):
    """One stable name per destination, without the API key."""
    names = []
    for destination in destinations:
        name = original = f"{destination['url']} [{destination['group']}]"
        number = 2
        while name in names:
            name = f'{original} #{number}'
            number += 1
        names.append(name)
    return names
