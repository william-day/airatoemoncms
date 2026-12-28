import json
import os
import signal
import subprocess
import sys
import time

import pytest
import yaml

import airatoemoncms as app
import make_golden
from upload_queue import UploadQueue, queue_names

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLE = os.path.join(HERE, '..', 'config', 'airatoemoncms.yml.example')


class Stop(BaseException):
    pass


class FakeBle:
    """connects: results for connect_uuid. reads: states or errors; Stop when used up."""

    def __init__(self, connects=(), reads=()):
        self.connects, self.reads = list(connects), list(reads)
        self.connected = False
        self.calls = []

    def connect_uuid(self, uuid):
        self.calls.append(('connect', uuid))
        result = self.connects.pop(0) if self.connects else True
        if isinstance(result, Exception):
            raise result
        self.connected = result
        return result

    def connect(self):
        raise AssertionError('connect() cannot work without the cloud login')

    def disconnect(self):
        self.calls.append(('disconnect',))
        self.connected = False

    def is_connected(self):
        return self.connected

    def get_system_check_state(self):
        if not self.reads:
            raise Stop
        item = self.reads.pop(0)
        if isinstance(item, tuple):  # error that also drops the connection
            self.connected = False
            item = item[0]
        if isinstance(item, Exception):
            raise item
        return item


class FakeAira:
    def __init__(self, *args, **kwargs):
        self.ble = FakeBle(*args, **kwargs)


@pytest.fixture
def sleeps(monkeypatch):
    """Records waits instead of sleeping, but lets the background uploads finish."""
    waits, uploaders = [], []

    class Recorded(app.Uploader):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            uploaders.append(self)

    def sleep(seconds):
        waits.append(seconds)
        assert all(u.wait_until_idle(10) for u in uploaders)

    monkeypatch.setattr(app, 'Uploader', Recorded)
    monkeypatch.setattr(app.time, 'sleep', sleep)
    return waits


def config(*destinations, **settings):
    return {'settings': {'aira_uuid': 'the-uuid', 'scan_interval': 10, 'retries_before_restart': 5,
                         'dhw_target_temp': 50, **settings},
            'destination': list(destinations), 'export_rules': {'r': make_golden.RULES}}


def test_calculations_and_export_match_original():
    with open(os.path.join(HERE, 'data', 'golden.json')) as f:
        golden = json.load(f)
    assert json.loads(json.dumps(make_golden.outputs(app))) == golden


def test_example_config_rules_find_calculated_values():
    with open(EXAMPLE) as f:
        example = yaml.safe_load(f)
    assert example['settings']['aira_uuid'] == 'SCAN'
    assert example['settings']['retry_failed_uploads'] is False
    assert example['destination'][0]['export_rule'] in example['export_rules']
    calculated = app.enrich_state(make_golden.state(), 50)['calculated_values']
    for rules in example['export_rules'].values():
        for path in rules.values():
            section, _, name = path.partition('/')
            assert section == 'system_check_state' or name in calculated


def test_upload_without_retry_is_unchanged(emoncms, sleeps, monkeypatch):
    monkeypatch.setattr(app, 'QUEUE_FILEPATH', '/nonexistent/queue')
    with pytest.raises(Stop):
        app.run(FakeAira(reads=[make_golden.state()]), config(emoncms.destination()))
    path, form = emoncms.requests[0]
    assert path == '/input/post'
    assert set(form) == {'node', 'fulljson', 'apikey'}
    names = list(emoncms.readings[0][2])
    assert len(names) > 5 and names == [n.strip() for n in names]


def test_upload_refused_with_status_200_is_reported(emoncms):
    emoncms.poison = 0
    with pytest.raises(Exception, match='Format error'):
        app.upload_to_emoncms({'a': 1}, emoncms.destination(), {'x': 'a'})


def test_api_key_is_not_logged(emoncms, caplog):
    caplog.set_level('DEBUG')
    app.upload_to_emoncms({'a': 1}, emoncms.destination(), {'x': 'a'})
    assert 'Posting to EmonCMS' in caplog.text
    assert 'SECRETKEY' not in caplog.text


def test_backoff_waits_and_disconnects_before_every_attempt(sleeps):
    aira = FakeAira(connects=[RuntimeError('Notify acquired')] * 3 + [False] * 3)
    assert app.connect_with_backoff(aira, 'the-uuid', 5) is False
    assert sleeps == [5, 10, 20, 40, 80]
    assert aira.ble.calls == [('disconnect',), ('connect', 'the-uuid')] * 6


def test_failing_startup_exits_with_error(sleeps):
    with pytest.raises(SystemExit) as e:
        app.run(FakeAira(connects=[False] * 6), config())
    assert e.value.code == 1


@pytest.mark.parametrize('error', [EOFError(), RuntimeError('Not connected')])
def test_lost_connection_reconnects_and_carries_on(emoncms, sleeps, error):
    aira = FakeAira(connects=[True, RuntimeError('busy'), True],
                    reads=[make_golden.state(), (error,), make_golden.state()])
    with pytest.raises(Stop):
        app.run(aira, config(emoncms.destination()))
    assert len(emoncms.readings) == 2
    assert sum(c[0] == 'connect' for c in aira.ble.calls) == 3


def test_read_error_while_connected_does_not_reconnect(emoncms, sleeps):
    aira = FakeAira(reads=[TimeoutError(), make_golden.state()])
    with pytest.raises(Stop):
        app.run(aira, config(emoncms.destination()))
    assert len(emoncms.readings) == 1
    assert sum(c[0] == 'connect' for c in aira.ble.calls) == 1


def test_connecting_without_ever_reading_gives_up(sleeps):
    aira = FakeAira(reads=[(RuntimeError('gone'),)] * 20)
    with pytest.raises(SystemExit) as e:
        app.run(aira, config())
    assert e.value.code == 1
    assert len(aira.ble.reads) == 14


def test_one_server_down_does_not_affect_the_other(emoncms, emoncms2, sleeps, monkeypatch, tmp_path):
    monkeypatch.setattr(app, 'QUEUE_FILEPATH', str(tmp_path / 'q'))
    clock = iter(range(1_800_000_000, 1_900_000_000, 5))
    monkeypatch.setattr(app.time, 'time', lambda: next(clock))
    emoncms.status = 503
    down, up = emoncms.destination(), emoncms2.destination()
    with pytest.raises(Stop):
        app.run(FakeAira(reads=[make_golden.state()] * 4), config(down, up, retry_failed_uploads=True))
    assert len(emoncms2.readings) == 4 and emoncms.readings == []
    queue = UploadQueue(str(tmp_path / 'q'))
    assert [queue.count(n) for n in queue_names([down, up])] == [4, 0]


def test_unusable_queue_file_falls_back_to_plain_upload(emoncms, sleeps, monkeypatch):
    monkeypatch.setattr(app, 'QUEUE_FILEPATH', '/nonexistent/queue')
    with pytest.raises(Stop):
        app.run(FakeAira(reads=[make_golden.state()]), config(emoncms.destination(), retry_failed_uploads=True))
    assert len(emoncms.readings) == 1


def test_queue_failing_while_running_still_sends_live_data(emoncms, tmp_path):
    queue = UploadQueue(str(tmp_path / 'q'))
    queue.close()
    app.upload_with_retry(queue, 'd', app.enrich_state(make_golden.state(), 50), emoncms.destination(),
                          make_golden.RULES, 1000)
    assert len(emoncms.readings) == 1


SCRIPT = '''
import sys
sys.path[:0] = [{app!r}, {here!r}]
import airatoemoncms as app, make_golden, test_app
class Aira(test_app.FakeAira):
    def __init__(self):
        super().__init__(reads=[make_golden.state()] * 9)
        real = self.ble.disconnect
        self.ble.disconnect = lambda: (real(), print("disconnect", flush=True))
app.AiraHome = Aira
app.LOGS_FILEPATH = {log!r}
{extra}
app.main()
'''


GOOD_CONFIG = 'app.load_config = lambda: test_app.config()'


def test_sigterm_disconnects_and_exits_cleanly(tmp_path):
    log = tmp_path / 'airatoemoncms.log'
    script = SCRIPT.format(app=os.path.join(HERE, '..', 'app'), here=HERE, log=str(log), extra=GOOD_CONFIG)
    process = subprocess.Popen([sys.executable, '-c', script], stdout=subprocess.PIPE, text=True)
    try:
        deadline = time.time() + 20
        while time.time() < deadline and not (log.exists() and 'Entering upload loop' in log.read_text()):
            time.sleep(0.1)
        process.send_signal(signal.SIGTERM)
        out, _ = process.communicate(timeout=10)
    finally:
        process.kill()
    assert process.returncode == 0
    assert out.split() == ['disconnect', 'disconnect']  # before connecting, and on the way out
    lines = log.read_text().splitlines()
    assert 'INFO Starting airatoemoncms' in lines[0] and 'pyairahome 3' in lines[0]
    assert 'INFO Stop requested' in lines[-2] and lines[-1].endswith('INFO Stopped')


@pytest.mark.parametrize('content, expected', [
    (None, 'FileNotFoundError'),
    ('settings: [\napi_key: SECRETKEY: x', 'Error'),
    ('settings: {}\ndestination: [{api_key: SECRETKEY}]\n', "KeyError('aira_uuid')"),
])
def test_reason_for_a_crash_is_in_the_log(tmp_path, content, expected):
    log, file = tmp_path / 'airatoemoncms.log', tmp_path / 'config.yml'
    if content:
        file.write_text(content)
    script = SCRIPT.format(app=os.path.join(HERE, '..', 'app'), here=HERE, log=str(log),
                           extra=f'app.CONFIG_FILEPATH = {str(file)!r}')
    assert subprocess.run([sys.executable, '-c', script], capture_output=True, timeout=30).returncode == 1
    text = log.read_text()
    assert 'CRITICAL Stopped by an unexpected error' in text and expected in text
    assert 'Traceback' in text and 'SECRETKEY' not in text
    assert text.splitlines()[-1].endswith('INFO Stopped')
