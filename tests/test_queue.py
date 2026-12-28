import shutil
from collections import namedtuple

import pytest

import upload_queue
from upload_queue import NotAuthorised, Rejected, RetryLater, UploadQueue, bulk_url, queue_names

T = 1_800_000_000


@pytest.fixture
def queue(tmp_path):
    q = UploadQueue(str(tmp_path / 'q'))
    yield q
    q.close()


def fill(queue, n, start=T):
    for i in range(n):
        queue._add('d', start + i * 10, {'v': i})


def drain(queue, emoncms, start, limit=200):
    cycles = 0
    while queue.count('d'):
        cycles += 1
        assert cycles < limit, 'backlog never clears'
        try:
            queue.upload('d', emoncms.destination(), start + cycles * 10, {'v': -cycles})
        except (RetryLater, Rejected):
            pass
    return cycles


def test_success_stores_nothing(queue, emoncms):
    queue.upload('d', emoncms.destination(), T + 0.9, {'v': 1.5})
    assert emoncms.readings == [(T, 'AiraHeatPump', {'v': 1.5})]
    assert queue.count('d') == 0


def test_outage_is_filled_in_order_with_original_times(queue, emoncms):
    emoncms.status = 503
    for i in range(12):
        with pytest.raises(RetryLater):
            queue.upload('d', emoncms.destination(), T + i * 10, {'v': i})
    assert queue.count('d') == 12
    emoncms.status = 200
    drain(queue, emoncms, T + 110)
    queue.upload('d', emoncms.destination(), T + 990, {'v': 99})
    assert emoncms.times == sorted(set(emoncms.times))
    assert [r[2]['v'] for r in emoncms.readings[:12]] == list(range(12))
    assert emoncms.requests[-1][0] == '/input/post'


def test_large_backlog_keeps_order(queue, emoncms):
    fill(queue, 350)
    cycles = drain(queue, emoncms, T + 3500)
    assert cycles == 4
    assert emoncms.times == [T + i * 10 for i in range(350)] + [T + 3500 + c * 10 for c in range(1, 5)]


def test_survives_restart(tmp_path, emoncms):
    first = UploadQueue(str(tmp_path / 'q'))
    fill(first, 3)
    first.close()
    second = UploadQueue(str(tmp_path / 'q'))
    assert second.count('d') == 3
    drain(second, emoncms, T + 100)
    assert len(emoncms.readings) == 4


def test_slow_server_gets_smaller_batches(queue, emoncms):
    fill(queue, 60)
    emoncms.max_items = 10
    drain(queue, emoncms, T + 600)
    assert emoncms.times == sorted(set(emoncms.times)) and len(emoncms.times) >= 60


def test_one_bad_reading_does_not_cost_the_others(queue, emoncms):
    fill(queue, 20)
    emoncms.poison = T + 70
    drain(queue, emoncms, T + 200)
    assert set(T + i * 10 for i in range(20)) - set(emoncms.times) == {T + 70}
    assert emoncms.times == sorted(set(emoncms.times))


def test_rejected_live_reading_is_not_queued(queue, emoncms):
    emoncms.poison = T
    with pytest.raises(Rejected):
        queue.upload('d', emoncms.destination(), T, {'v': 1})
    assert queue.count('d') == 0


def test_refused_api_key_keeps_backlog(queue, emoncms):
    fill(queue, 5)
    emoncms.status = 401
    with pytest.raises(NotAuthorised):
        queue.upload('d', emoncms.destination(), T + 60, {'v': 1})
    assert queue.count('d') == 5


def test_unreachable_server_is_queued(queue):
    dest = {'url': 'http://127.0.0.1:9/input/post', 'group': 'g', 'api_key': 'SECRETKEY', 'timeout': 1}
    with pytest.raises(RetryLater):
        queue.upload('d', dest, T, {'v': 1})
    assert queue.count('d') == 1


def test_readings_older_than_31_days_are_dropped(queue):
    fill(queue, 2)
    queue._add('d', T + 31 * 86400 + 5, {'v': 1})
    assert queue.count('d') == 2


def test_low_disk_stops_queueing(queue, monkeypatch, caplog):
    usage = namedtuple('usage', 'free')
    monkeypatch.setattr(upload_queue.shutil, 'disk_usage', lambda p: usage(499 * 1000**2))
    fill(queue, 3)
    assert queue.count('d') == 0
    assert caplog.text.count('low disk space') == 1


def test_not_a_number_is_left_out(queue, emoncms):
    queue.upload('d', emoncms.destination(), T, {'a': float('nan'), 'b': 1})
    assert emoncms.readings[0][2] == {'b': 1}


def test_api_key_is_not_stored(queue, tmp_path, emoncms):
    emoncms.status = 500
    dest = emoncms.destination()
    with pytest.raises(RetryLater):
        queue.upload(queue_names([dest])[0], dest, T, {'v': 1})
    queue.close()
    assert all(b'SECRETKEY' not in f.read_bytes() for f in tmp_path.iterdir())


def test_names_and_bulk_address():
    d = {'url': 'https://e/input/post', 'group': 'g'}
    assert len(set(queue_names([d, d, {**d, 'group': 'h'}]))) == 3
    assert bulk_url('https://e/emoncms/input/post.json') == 'https://e/emoncms/input/bulk.json'
    with pytest.raises(ValueError):
        bulk_url('https://e/other')
