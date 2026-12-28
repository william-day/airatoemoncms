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
MAX_PER_SCAN = 10               # queued readings sent per scan and destination
MAX_SECONDS_PER_SCAN = 3        # stop sending the backlog after this long
WARN_INTERVAL = 3600            # seconds between repeats of the same warning


class RetryLater(Exception):
    """The server could not be reached or did not give a proper answer."""


class NotAuthorised(Exception):
    """The API key was refused. The readings themselves may be fine."""


class Rejected(Exception):
    """The server will never accept this data."""


def upload_form(destination, values, timestamp=None):
    """The form for input/post, used for every upload so input names always match.

    It must be "fulljson". Emoncms does not read the older "data" field as JSON, and
    keeps the space after each comma as part of the input name (emoncms issue 641).
    """
    form = {'node': destination['group'], 'fulljson': json.dumps(values), 'apikey': destination['api_key']}
    if timestamp is not None:
        form['time'] = timestamp
    return form


def read_reply(text):
    """True if Emoncms accepted the data, False if it refused it, None if it is not a proper answer.

    The status code is not enough. Emoncms refuses bad data with status 200, and while
    starting up it sends PHP error pages with status 200 as well.
    """
    if text.strip().strip('"') == 'ok':
        return True
    try:
        reply = json.loads(text)
    except ValueError:
        return None
    success = reply.get('success') if isinstance(reply, dict) else None
    return success if isinstance(success, bool) else None


def post(url, data, timeout):
    try:
        response = requests.post(url, data=data, timeout=timeout)
    except requests.exceptions.RequestException as e:
        raise RetryLater(f"Exception: {e}")
    status, text = response.status_code, response.text.strip()
    detail = f"Response code: {status} Text: {text[:200]}"
    if status in (401, 403):
        raise NotAuthorised(detail)
    answer = read_reply(text)
    if status == 200 and answer is True:
        return
    # Only give up on a reading if Emoncms itself clearly refused it. Anything else,
    # such as an error page, may be temporary.
    if status in (400, 413, 422) or (status == 200 and answer is False):
        raise Rejected(detail)
    raise RetryLater(detail)


class UploadQueue:
    def __init__(self, path):
        self._directory = os.path.dirname(path) or '.'
        self._last_warning = {}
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

    def keep(self, dest, timestamp, values):
        """Store a reading to be sent later."""
        self._add(dest, int(timestamp), {k: v for k, v in values.items() if math.isfinite(v)})

    def _delete(self, ids):
        with self._db:
            self._db.executemany('DELETE FROM readings WHERE id=?', [(i,) for i in ids])

    def upload(self, dest, destination, timestamp, values):
        """Send part of any backlog, then this reading. Raises if an upload failed."""
        timestamp = int(timestamp)
        # NaN and infinity are not valid JSON and would be rejected
        values = {k: v for k, v in values.items() if math.isfinite(v)}
        if not values:
            return
        try:
            up_to_date = self._send_backlog(dest, destination)
            if up_to_date:
                self._send(destination, timestamp, values)
        except RetryLater:
            self._add(dest, timestamp, values)
            raise
        if not up_to_date:
            # Older readings are still waiting, so this one has to queue behind them
            self._add(dest, timestamp, values)

    @staticmethod
    def _send(destination, timestamp, values):
        post(destination['url'], upload_form(destination, values, timestamp), destination.get('timeout', 5))

    def _send_backlog(self, dest, destination):
        """Send the oldest readings first. Returns True if none are left."""
        rows = self._db.execute('SELECT id, time, data FROM readings WHERE dest=? ORDER BY time, id LIMIT ?',
                                (dest, MAX_PER_SCAN + 1)).fetchall()
        if not rows:
            return True
        started = time.monotonic()
        done = []
        try:
            for row_id, row_time, data in rows[:MAX_PER_SCAN]:
                if time.monotonic() - started > MAX_SECONDS_PER_SCAN:
                    break
                try:
                    self._send(destination, row_time, json.loads(zlib.decompress(data)))
                except Rejected as e:
                    logger.error(f"Upload queue: dropping one rejected reading for {dest}: {e}")
                done.append(row_id)
        finally:
            self._delete(done)
        if len(done) < len(rows):
            return False
        logger.warning(f"Upload queue: backlog cleared for {dest}")
        return True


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
