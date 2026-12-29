import json
import os
import signal
import subprocess
import sys
import time

import pytest
import yaml

import airatoemoncms as app
import calculations
import emoncms as emoncms_module
import make_golden
import uploader as uploader_module
from config import check_config
from upload_queue import UploadQueue, make_queue_names

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLE = os.path.join(HERE, '..', 'config', 'airatoemoncms.yml.example')


class Stop(BaseException):
    pass


class FakeBle:
    """connects: results for connect_uuid. reads: states or errors; Stop when used up.

    states, configurations: answers or errors; the last one is repeated.
    """

    def __init__(self, connects=(), reads=(), states=({},), configurations=({},)):
        self.connects, self.reads = list(connects), list(reads)
        self.states, self.configurations = list(states), list(configurations)
        self.requests = []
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

    def get_states(self):
        return self.answer('state', self.states)

    def get_configuration(self):
        return self.answer('configuration', self.configurations)

    def answer(self, name, answers):
        self.requests.append(name)
        item = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(item, Exception):
            raise item
        return item

    def get_system_check_state(self):
        self.requests.append('reading')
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


@pytest.fixture(autouse=True)
def snapshot_path(monkeypatch, tmp_path):
    path = tmp_path / 'heatpump.json'
    monkeypatch.setattr(app, 'SNAPSHOT_PATH', str(path))
    return path


@pytest.fixture
def sleeps(monkeypatch):
    """Records waits instead of sleeping, but lets the background uploads finish."""
    waits, uploaders = [], []

    class Recorded(uploader_module.Uploader):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            uploaders.append(self)

    def sleep(seconds):
        waits.append(seconds)
        assert all(u.wait_until_idle(10) for u in uploaders)

    monkeypatch.setattr(uploader_module, 'Uploader', Recorded)
    monkeypatch.setattr(app.time, 'sleep', sleep)
    return waits


def config(*destinations, **settings):
    return {'settings': {'aira_uuid': 'the-uuid', 'scan_interval': 10, 'retries_before_restart': 5,
                         'dhw_target_temp': 50, **settings},
            'destination': list(destinations), 'export_rules': {'r': make_golden.RULES}}


def monitor(monkeypatch, aira, cfg):
    monkeypatch.setattr(app, 'AiraHome', lambda: aira)
    app.monitor_heatpump(cfg)


def stored(path, destinations):
    """Number of readings waiting for each destination."""
    return [len(UploadQueue(str(path), name, d)) for name, d in zip(make_queue_names(destinations), destinations)]


def test_calculations_and_export_match_original(monkeypatch):
    monkeypatch.setattr(calculations, 'hold_scans_left', 0)
    with open(os.path.join(HERE, 'data', 'golden.json')) as f:
        golden = json.load(f)
    new = make_golden.outputs(calculations.add_calculated_values, emoncms_module.select_values)
    assert json.loads(json.dumps(new)) == golden


def test_calculations_leave_the_original_state_alone():
    state = make_golden.state()
    calculations.add_calculated_values(state, 50)
    assert state == make_golden.state()


def test_example_config_is_valid_and_finds_calculated_values():
    with open(EXAMPLE) as f:
        example = yaml.safe_load(f)
    check_config(example)
    assert example['settings']['aira_uuid'] == 'SCAN'
    assert example['settings']['retry_failed_uploads'] is True
    calculated = calculations.add_calculated_values(make_golden.state(), 50)['calculated_values']
    for rules in example['export_rules'].values():
        for path in rules.values():
            section, _, name = path.partition('/')
            assert section == 'system_check_state' or name in calculated


def test_upload_without_retry_sends_no_time(emoncms, sleeps, monkeypatch):
    monkeypatch.setattr(app, 'QUEUE_PATH', '/nonexistent/queue')
    with pytest.raises(Stop):
        monitor(monkeypatch, FakeAira(reads=[make_golden.state()]), config(emoncms.destination()))
    path, form = emoncms.requests[0]
    assert path == '/input/post'
    assert set(form) == {'node', 'fulljson', 'apikey'}
    names = list(emoncms.readings[0][2])
    assert len(names) > 5 and names == [n.strip() for n in names]


def test_backoff_waits_and_disconnects_before_every_attempt(sleeps):
    aira = FakeAira(connects=[RuntimeError('Notify acquired')] * 3 + [False] * 3)
    assert app.connect_with_backoff(aira, config()['settings']) is False
    assert sleeps == [5, 10, 20, 40, 80]
    assert aira.ble.calls == [('disconnect',), ('connect', 'the-uuid')] * 6


def test_failing_startup_exits_with_error(sleeps, monkeypatch):
    aira = FakeAira(connects=[False] * 6)
    with pytest.raises(SystemExit) as e:
        monitor(monkeypatch, aira, config())
    assert e.value.code == 1
    assert aira.ble.calls[-1] == ('disconnect',)


@pytest.mark.parametrize('error', [EOFError(), RuntimeError('Not connected')])
def test_lost_connection_reconnects_and_carries_on(emoncms, sleeps, monkeypatch, error):
    aira = FakeAira(connects=[True, RuntimeError('busy'), True],
                    reads=[make_golden.state(), (error,), make_golden.state()])
    with pytest.raises(Stop):
        monitor(monkeypatch, aira, config(emoncms.destination()))
    assert len(emoncms.readings) == 2
    assert sum(c[0] == 'connect' for c in aira.ble.calls) == 3


def test_read_error_while_connected_does_not_reconnect(emoncms, sleeps, monkeypatch):
    aira = FakeAira(reads=[TimeoutError(), make_golden.state()])
    with pytest.raises(Stop):
        monitor(monkeypatch, aira, config(emoncms.destination()))
    assert len(emoncms.readings) == 1
    assert sum(c[0] == 'connect' for c in aira.ble.calls) == 1


def test_connecting_without_ever_reading_gives_up(sleeps, monkeypatch):
    aira = FakeAira(reads=[(RuntimeError('gone'),)] * 20)
    with pytest.raises(SystemExit) as e:
        monitor(monkeypatch, aira, config())
    assert e.value.code == 1
    assert len(aira.ble.reads) == 14


def test_clock_correction_does_not_pause_reading(emoncms, sleeps, monkeypatch):
    clock = iter(range(1_800_000_000, 0, -3600))  # an hour earlier at every look
    monkeypatch.setattr(app.time, 'time', lambda: next(clock))
    with pytest.raises(Stop):
        monitor(monkeypatch, FakeAira(reads=[make_golden.state()] * 3), config(emoncms.destination()))
    assert len(sleeps) == 3 and all(0 <= wait <= 10 for wait in sleeps)


def test_one_server_down_does_not_affect_the_other(emoncms, emoncms2, sleeps, monkeypatch, tmp_path):
    monkeypatch.setattr(app, 'QUEUE_PATH', str(tmp_path / 'q'))
    emoncms.status = 503
    down, up = emoncms.destination(), emoncms2.destination()
    with pytest.raises(Stop):
        monitor(monkeypatch, FakeAira(reads=[make_golden.state()] * 4), config(down, up, retry_failed_uploads=True))
    assert len(emoncms2.readings) == 4 and emoncms.readings == []
    assert stored(tmp_path / 'q', [down, up]) == [4, 0]


def test_unusable_queue_file_falls_back_to_plain_upload(emoncms, sleeps, monkeypatch, caplog):
    monkeypatch.setattr(app, 'QUEUE_PATH', '/nonexistent/queue')
    with pytest.raises(Stop):
        monitor(monkeypatch, FakeAira(reads=[make_golden.state()]), config(emoncms.destination(), retry_failed_uploads=True))
    assert len(emoncms.readings) == 1
    assert caplog.text.count('Upload retry is off') == 1


def test_retry_is_announced_once(emoncms, emoncms2, sleeps, monkeypatch, tmp_path, caplog):
    caplog.set_level('INFO')
    monkeypatch.setattr(app, 'QUEUE_PATH', str(tmp_path / 'q'))
    with pytest.raises(Stop):
        monitor(monkeypatch, FakeAira(reads=[make_golden.state()]),
                config(emoncms.destination(), emoncms2.destination(), retry_failed_uploads=True))
    assert caplog.text.count('will be kept') == 1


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
app.LOG_PATH = {log!r}
app.SNAPSHOT_PATH = {log!r} + '.json'
{extra}
app.main()
'''


GOOD_CONFIG = 'app.load_config = lambda path: test_app.config()'


def test_sigterm_disconnects_and_exits_cleanly(tmp_path):
    log = tmp_path / 'airatoemoncms.log'
    script = SCRIPT.format(app=os.path.join(HERE, '..', 'app'), here=HERE, log=str(log), extra=GOOD_CONFIG)
    process = subprocess.Popen([sys.executable, '-c', script], stdout=subprocess.PIPE, text=True)
    try:
        deadline = time.time() + 20
        while time.time() < deadline and not (log.exists() and 'INFO Connected' in log.read_text()):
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


def run_with(tmp_path, extra):
    log = tmp_path / 'airatoemoncms.log'
    script = SCRIPT.format(app=os.path.join(HERE, '..', 'app'), here=HERE, log=str(log), extra=extra)
    assert subprocess.run([sys.executable, '-c', script], capture_output=True, timeout=30).returncode == 1
    text = log.read_text()
    assert 'SECRETKEY' not in text and text.splitlines()[-1].endswith('INFO Stopped')
    return text


def test_reason_for_a_crash_is_in_the_log(tmp_path):
    text = run_with(tmp_path, GOOD_CONFIG + '\napp.connect_with_backoff = lambda *args: 1 / 0')
    assert "CRITICAL Stopped by an unexpected error: ZeroDivisionError" in text and 'Traceback' in text


def test_config_problem_is_one_clear_line(tmp_path):
    text = run_with(tmp_path, f"app.CONFIG_PATH = {str(tmp_path / 'missing.yml')!r}")
    assert 'CRITICAL Configuration problem:' in text and 'missing.yml does not exist' in text
    assert 'Traceback' not in text and len(text.splitlines()) == 3
