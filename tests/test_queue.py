import shutil
from collections import namedtuple

import pytest

import upload_queue
from upload_queue import NotAuthorised, Rejected, RetryLater, UploadQueue, queue_names

T = 1_800_000_000


@pytest.fixture
def queue(tmp_path):
    q = UploadQueue(str(tmp_path / 'q'))
    yield q
    q.close()


def fill(queue, n, start=T):
    for i in range(n):
        queue._add('d', start + i * 10, {'v': i})


def drain(queue, emoncms, start, values=None, limit=200):
    cycles = 0
    while queue.count('d'):
        cycles += 1
        assert cycles < limit, 'backlog never clears'
        try:
            queue.upload('d', emoncms.destination(), start + cycles * 10, values or {'v': -cycles})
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
    fill(queue, 45)
    cycles = drain(queue, emoncms, T + 450)
    assert cycles == 5
    assert emoncms.times == [T + i * 10 for i in range(45)] + [T + 450 + c * 10 for c in range(1, 6)]


def test_survives_restart(tmp_path, emoncms):
    first = UploadQueue(str(tmp_path / 'q'))
    fill(first, 3)
    first.close()
    second = UploadQueue(str(tmp_path / 'q'))
    assert second.count('d') == 3
    drain(second, emoncms, T + 100)
    assert len(emoncms.readings) == 4


def test_slow_server_does_not_hold_up_the_scan(queue, emoncms, monkeypatch):
    fill(queue, 8)
    clock = iter(range(0, 1000, 2))  # every look at the clock is 2 seconds later
    monkeypatch.setattr(upload_queue.time, 'monotonic', lambda: next(clock))
    queue.upload('d', emoncms.destination(), T + 80, {'v': 8})
    assert emoncms.times == [T]
    assert queue.count('d') == 8


def test_outage_during_catch_up_neither_loses_nor_repeats(queue, emoncms, monkeypatch):
    fill(queue, 8)
    handle, count = emoncms.handle, iter(range(100))
    monkeypatch.setattr(emoncms, 'handle', lambda p, f: (503, 'x') if next(count) == 4 else handle(p, f))
    with pytest.raises(RetryLater):
        queue.upload('d', emoncms.destination(), T + 80, {'v': 8})
    assert (len(emoncms.times), queue.count('d')) == (4, 5)
    queue.upload('d', emoncms.destination(), T + 90, {'v': 9})
    assert emoncms.times == [T + i * 10 for i in range(10)]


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


def test_destination_names_are_unique():
    d = {'url': 'https://e/input/post', 'group': 'g'}
    assert len(set(queue_names([d, d, {**d, 'group': 'h'}]))) == 3


@pytest.mark.parametrize('trims_names', [False, True])
def test_recovered_readings_use_the_same_input_names_as_live_ones(queue, emoncms, trims_names):
    emoncms.trims_names = trims_names
    values = {'heatpump_elec': 1, 'heatpump_heat': 2.5, 'heatpump_flowT': 3}
    queue.upload('d', emoncms.destination(), T, values)
    emoncms.status = 503
    for i in (1, 2, 3):
        with pytest.raises(RetryLater):
            queue.upload('d', emoncms.destination(), T + i * 10, values)
    emoncms.status = 200
    drain(queue, emoncms, T + 40, values)
    assert len(emoncms.readings) >= 5
    assert {tuple(r[2]) for r in emoncms.readings} == {tuple(values)}


def test_old_data_field_would_keep_the_spaces(emoncms):
    # Why upload_form uses fulljson
    assert list(emoncms.parse_post('{"a": 1, "b": 2}')) == ['a', ' b']


# Seen on 2026-12-28 while Emoncms was starting and its database was not ready
STARTUP_PAGE = ('<br />\n<b>Fatal error</b>:  Uncaught mysqli_sql_exception: No such file or directory '
                'in /var/www/emoncms/index.php:74\nStack trace:\n#0 {main}')


@pytest.mark.parametrize('text, answer', [
    ('ok', True), ('"ok"', True), ('{"success": true}', True), ('{"success": false, "message": "x"}', False),
    ('', None), ('true', None), ('{}', None), (STARTUP_PAGE, None)])
def test_replies(text, answer):
    assert upload_queue.read_reply(text) is answer


@pytest.mark.parametrize('page', [STARTUP_PAGE, ''])
def test_nothing_is_lost_while_emoncms_starts_up(queue, emoncms, page):
    emoncms.status = 503
    for i in range(6):
        with pytest.raises(RetryLater):
            queue.upload('d', emoncms.destination(), T + i * 10, {'v': i})
    emoncms.status, emoncms.page = 200, page
    for i in range(6, 9):
        with pytest.raises(RetryLater):
            queue.upload('d', emoncms.destination(), T + i * 10, {'v': i})
    emoncms.page = None
    queue.upload('d', emoncms.destination(), T + 90, {'v': 9})
    assert emoncms.times == [T + i * 10 for i in range(10)]
    assert queue.count('d') == 0


@pytest.mark.parametrize('status', [302, 404])
def test_unclear_status_is_kept(queue, emoncms, status):
    emoncms.status = status
    with pytest.raises(RetryLater):
        queue.upload('d', emoncms.destination(), T, {'v': 1})
    assert queue.count('d') == 1
