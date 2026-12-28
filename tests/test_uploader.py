import threading
import time

import pytest

import airatoemoncms as app
import make_golden
import uploader as uploader_module
from test_app import FakeAira, Stop, config, monitor, stored
from uploader import MAX_WAITING, Uploader

RULES = {'v': 'v'}


@pytest.fixture
def hanging(emoncms, monkeypatch):
    """Emoncms that does not answer until released."""
    handle, emoncms.release, emoncms.entered = emoncms.handle, threading.Event(), threading.Event()

    def wait_then_handle(path, form):
        emoncms.entered.set()
        emoncms.release.wait(20)
        return handle(path, form)
    monkeypatch.setattr(emoncms, 'handle', wait_then_handle)
    yield emoncms
    emoncms.release.set()


def start(emoncms, queue_path):
    """An uploader that is busy with its first reading."""
    uploader = Uploader(emoncms.destination(timeout=15), RULES, 'd', queue_path)
    uploader.submit(0, {'v': 0})
    assert emoncms.entered.wait(5)
    return uploader


def sent(emoncms):
    return [r[2]['v'] for r in emoncms.readings]


def test_readings_wait_in_order_with_retry(hanging, tmp_path):
    uploader = start(hanging, str(tmp_path / 'q'))
    for i in range(1, 5):
        uploader.submit(i, {'v': i})
    hanging.release.set()
    assert uploader.wait_until_idle(5)
    assert sent(hanging) == [0, 1, 2, 3, 4] and hanging.times == [0, 1, 2, 3, 4]


def test_only_newest_waits_without_retry(hanging):
    uploader = start(hanging, None)
    for i in range(1, 5):
        uploader.submit(i, {'v': i})
    hanging.release.set()
    assert uploader.wait_until_idle(5)
    assert sent(hanging) == [0, 4]


def test_waiting_readings_are_limited_reported_once_and_stored(hanging, tmp_path, caplog):
    uploader = start(hanging, str(tmp_path / 'q'))
    for i in range(1, MAX_WAITING + 11):
        uploader.submit(i, {'v': i})
    uploader.request_stop(0)
    uploader.finish(0)
    queue = uploader_module.UploadQueue(str(tmp_path / 'q'), 'd', hanging.destination())
    times = [t for t, in queue._db.execute('SELECT time FROM readings ORDER BY time')]
    assert times == [0] + list(range(11, MAX_WAITING + 11))
    assert caplog.text.count('are slow') == 1


def test_errors_do_not_stop_the_thread(emoncms, caplog):
    uploader = Uploader(emoncms.destination(), RULES, 'd')
    emoncms.status = 500
    uploader.submit(1, {'v': 1})
    assert uploader.wait_until_idle(5)
    emoncms.status = 200
    uploader.submit(2, {'v': 2})
    assert uploader.wait_until_idle(5)
    assert sent(emoncms) == [2] and 'Response code: 500' in caplog.text


def test_stop_finishes_what_is_waiting(emoncms, tmp_path):
    uploader = Uploader(emoncms.destination(), RULES, 'd', str(tmp_path / 'q'))
    for i in range(20):
        uploader.submit(i, {'v': i})
    uploader.request_stop(5)
    uploader.finish(5)
    assert sent(emoncms) == list(range(20))


def test_file_trouble_while_running_still_sends_live_data(emoncms, tmp_path, caplog):
    uploader = Uploader(emoncms.destination(), RULES, 'd', str(tmp_path / 'q'))
    uploader.submit(1000, {'v': 1})
    assert uploader.wait_until_idle(5)

    def broken(*args):
        raise uploader_module.STORAGE_ERRORS[0]('disk problem')
    uploader._queue.upload = broken
    uploader.submit(1010, {'v': 2})
    assert uploader.wait_until_idle(5)
    assert emoncms.times == [1000, 1010] and 'disk problem' in caplog.text


@pytest.mark.parametrize('retry', [True, False])
def test_hanging_server_holds_up_nothing(hanging, emoncms2, monkeypatch, tmp_path, retry):
    """As on 2026-12-28 at 19:32, when one upload stopped everything for three minutes."""
    monkeypatch.setattr(app, 'QUEUE_PATH', str(tmp_path / 'q'))
    monkeypatch.setattr(uploader_module, 'STOP_SENDING_AFTER', 0.1)
    monkeypatch.setattr(uploader_module, 'STOP_WAITING_AFTER', 0.3)
    destinations = [hanging.destination(timeout=15), emoncms2.destination()]
    started = time.monotonic()
    with pytest.raises(Stop):
        # Slightly over a second apart, so every reading has its own time
        monitor(monkeypatch, FakeAira(reads=[make_golden.state()] * 5),
                config(*destinations, retry_failed_uploads=retry, scan_interval=1.01))
    assert time.monotonic() - started < 8
    assert len(emoncms2.readings) == 5
    if retry:
        # Nothing for the hanging server is lost: it is all kept for the next start
        assert stored(tmp_path / 'q', destinations) == [5, 0]
