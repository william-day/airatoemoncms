import threading
import time

import pytest

import airatoemoncms as app
import make_golden
from test_app import FakeAira, Stop, config
from upload_queue import UploadQueue, queue_names
from uploader import MAX_WAITING, Uploader


class Blocked:
    """A sender that hangs until released."""

    def __init__(self):
        self.sent, self.release, self.entered = [], threading.Event(), threading.Event()

    def __call__(self, timestamp, state):
        self.entered.set()
        self.release.wait(10)
        self.sent.append(timestamp)


def blocked_uploader(keep_all):
    sender = Blocked()
    uploader = Uploader('x', lambda: sender, keep_all)
    uploader.submit(0, None)
    assert sender.entered.wait(5)
    return uploader, sender


def test_readings_wait_in_order_with_retry():
    uploader, sender = blocked_uploader(True)
    for i in range(1, 5):
        uploader.submit(i, None)
    sender.release.set()
    assert uploader.wait_until_idle(5)
    assert sender.sent == [0, 1, 2, 3, 4]


def test_only_newest_waits_without_retry():
    uploader, sender = blocked_uploader(False)
    for i in range(1, 5):
        uploader.submit(i, None)
    sender.release.set()
    assert uploader.wait_until_idle(5)
    assert sender.sent == [0, 4]


def test_waiting_readings_are_limited_and_reported_once(caplog):
    uploader, sender = blocked_uploader(True)
    for i in range(1, MAX_WAITING + 11):
        uploader.submit(i, None)
    uploader.request_stop(0)
    left = uploader.join(0)
    sender.release.set()
    assert [t for t, _ in left] == [0] + list(range(11, MAX_WAITING + 11))
    assert caplog.text.count('are slow') == 1


def test_errors_do_not_stop_the_thread(caplog):
    sent = []

    def send(timestamp, state):
        if timestamp == 1:
            raise RuntimeError('problem')
        sent.append(timestamp)
    uploader = Uploader('x', lambda: send, True)
    uploader.submit(1, None)
    uploader.submit(2, None)
    assert uploader.wait_until_idle(5)
    assert sent == [2] and 'problem' in caplog.text


def test_stop_finishes_what_is_waiting():
    sent = []
    uploader = Uploader('x', lambda: lambda t, s: sent.append(t), True)
    for i in range(20):
        uploader.submit(i, None)
    uploader.request_stop(5)
    assert uploader.join(5) == [] and sent == list(range(20))


@pytest.mark.parametrize('retry', [True, False])
def test_hanging_server_holds_up_nothing(emoncms, emoncms2, monkeypatch, tmp_path, retry):
    """As on 2026-12-28 at 19:32, when one upload stopped everything for three minutes."""
    monkeypatch.setattr(app, 'QUEUE_FILEPATH', str(tmp_path / 'q'))
    monkeypatch.setattr(app, 'STOP_SENDING_AFTER', 0.1)
    monkeypatch.setattr(app, 'STOP_WAITING_AFTER', 0.3)
    release = threading.Event()
    monkeypatch.setattr(emoncms, 'handle', lambda path, form: (release.wait(20), (503, ''))[1])
    hanging, good = emoncms.destination(timeout=15), emoncms2.destination()
    aira = FakeAira(reads=[make_golden.state()] * 5)
    started = time.monotonic()
    with pytest.raises(Stop):
        # Slightly over a second apart, so every reading has its own time
        app.run(aira, config(hanging, good, retry_failed_uploads=retry, scan_interval=1.01))
    assert time.monotonic() - started < 8
    assert len(emoncms2.readings) == 5
    if retry:
        # Nothing for the hanging server is lost: it is all kept for the next start
        queue = UploadQueue(str(tmp_path / 'q'))
        assert [queue.count(n) for n in queue_names([hanging, good])] == [5, 0]
    release.set()


def test_kept_readings_are_sent_after_restart(emoncms, tmp_path):
    queue = UploadQueue(str(tmp_path / 'q'))
    queue.keep('d', 1000.7, {'v': 1})
    queue.upload('d', emoncms.destination(), 1010, {'v': 2})
    assert emoncms.times == [1000, 1010]
