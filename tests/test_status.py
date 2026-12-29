"""The data that is read every few minutes: target temperature, versions and configuration."""
import datetime
import json

import pytest

import airatoemoncms as app
import make_golden
from snapshot import Snapshot
from test_app import FakeAira, Stop, config, monitor, sleeps, snapshot_path  # noqa: F401 (fixtures)


def heatpump_state(target=48.5, **versions):
    return {'state': {'target_hot_water_temperature': target, 'versions': versions,
                      'time': datetime.datetime(2026, 12, 29, 9, 0)}}


CONFIGURATION = {'config': {'away_mode': {'room_temperature_change': -3.0}}}


@pytest.fixture
def run(emoncms, sleeps, monkeypatch):  # noqa: F811
    """Runs a number of scans, by default with the extra data always due. Returns the fake Bluetooth."""
    def run(states, configurations=(CONFIGURATION,), scans=4, interval=0):
        monkeypatch.setattr(app, 'STATUS_INTERVAL', interval)
        aira = FakeAira(reads=[make_golden.state()] * scans, states=states, configurations=configurations)
        with pytest.raises(Stop):
            monitor(monkeypatch, aira, config(emoncms.destination()))
        assert len(emoncms.readings) == scans
        return aira.ble
    return run


def targets(emoncms):
    return [float(values['heatpump_dhwTargetT']) for _, _, values in emoncms.readings]


def test_target_comes_from_the_heatpump_after_the_first_reading(run, emoncms):
    run([heatpump_state(48.5), heatpump_state(52)], scans=4)
    assert targets(emoncms) == [50, 48.5, 48.5, 52]


def test_target_is_logged_once_and_when_it_changes(run, caplog):
    caplog.set_level('INFO')
    run([heatpump_state(50), heatpump_state(50), heatpump_state(0), heatpump_state(52)], scans=10)
    lines = [r.getMessage() for r in caplog.records if 'Hot water target' in r.getMessage()]
    assert lines == ['Hot water target temperature from the heatpump: 50',
                     'Hot water target temperature changed: 50 -> 52']


@pytest.mark.parametrize('bad', [heatpump_state(0), heatpump_state(None), heatpump_state('NaN'),
                                 heatpump_state(float('nan')), {'state': {'versions': {}}},
                                 {'error': 'DATA_RESPONSE_ERROR_NOT_SUPPORTED'}, {}, TimeoutError()])
def test_unusable_target_keeps_the_last_good_one(run, emoncms, bad):
    run([heatpump_state(48.5), bad], scans=5)
    assert targets(emoncms) == [50, 48.5, 48.5, 48.5, 48.5]


def test_failures_do_not_stop_readings_or_reconnect(run, emoncms, caplog):
    ble = run([TimeoutError('no answer')], [TimeoutError('no answer')], scans=12)
    assert targets(emoncms) == [50] * 12
    assert sum(c[0] == 'connect' for c in ble.calls) == 1
    assert caplog.text.count('Could not read the heatpump') == 12
    assert 'Reading failed' not in caplog.text


def test_read_once_per_interval_and_never_two_in_one_scan(run):
    ble = run([heatpump_state()], scans=5, interval=300)
    assert ble.requests == ['reading', 'state', 'reading', 'configuration'] + ['reading'] * 4


def test_interval_starts_again(monkeypatch, tmp_path):
    clock = [1000.0]
    monkeypatch.setattr(app.time, 'monotonic', lambda: clock[0])
    aira, status = FakeAira(states=[heatpump_state()], configurations=[CONFIGURATION]), app.HeatpumpStatus(50)
    for clock[0] in range(1000, 1620, 10):
        status.update(aira)
    assert aira.ble.requests == ['state', 'configuration'] * 3  # at 1000, 1300 and 1600 seconds


def test_versions_are_logged_once_and_when_they_change(run, caplog):
    caplog.set_level('INFO')
    run([heatpump_state(cm='1.2', ccv='7', unused=''), heatpump_state(cm='1.2', ccv='7'),
         heatpump_state(cm='1.3', ccv=''), heatpump_state(cm='1.3', ccv='7')], scans=10)
    lines = [r.getMessage() for r in caplog.records if 'Heatpump software' in r.getMessage()]
    assert lines == ['Heatpump software: cm 1.2, ccv 7', 'Heatpump software changed: cm 1.2 -> 1.3']


def test_version_change_while_the_app_was_stopped_is_logged(run, snapshot_path, caplog):  # noqa: F811
    Snapshot(str(snapshot_path)).save('state', heatpump_state(cm='1.2')['state'])
    run([heatpump_state(cm='1.3')])
    assert 'Heatpump software changed: cm 1.2 -> 1.3' in caplog.text


def test_file_has_both_sections(run, snapshot_path):  # noqa: F811
    run([heatpump_state(48.5)])
    saved = json.loads(snapshot_path.read_text())
    assert saved['state']['values']['target_hot_water_temperature'] == 48.5
    assert saved['state']['values']['time'] == '2026-12-29 09:00:00'
    assert saved['configuration']['values'] == CONFIGURATION['config']
    for section in saved.values():
        assert datetime.datetime.fromisoformat(section['read_at']).tzinfo
    assert [p.name for p in snapshot_path.parent.iterdir()] == ['heatpump.json']


def test_failed_read_keeps_the_saved_section_after_a_restart(run, snapshot_path):  # noqa: F811
    old = {'read_at': '2026-01-01T00:00:00+00:00', 'values': {'a': 1}}
    snapshot_path.write_text(json.dumps({'configuration': old}))
    run([heatpump_state()], [TimeoutError()])
    saved = json.loads(snapshot_path.read_text())
    assert saved['configuration'] == old and saved['state']['values']


@pytest.mark.parametrize('content', ['{"state": {"val', '[]', '{"state": 3}', '{"state": {"values": {"versions": 1}}}'])
def test_damaged_file_is_replaced(run, snapshot_path, content):  # noqa: F811
    snapshot_path.write_text(content)
    run([heatpump_state()])
    assert set(json.loads(snapshot_path.read_text())) == {'state', 'configuration'}


def test_unwritable_folder_is_reported_once_and_target_still_works(run, emoncms, monkeypatch, caplog):
    monkeypatch.setattr(app, 'SNAPSHOT_PATH', '/nonexistent/heatpump.json')
    run([heatpump_state(48.5)], scans=6)
    assert targets(emoncms)[1:] == [48.5] * 5
    assert caplog.text.count('Could not write') == 1
