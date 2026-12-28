import gzip
import logging
import os
import time

import pytest

import monthly_log
import split_log
from log_format import OneLineFormatter
from monthly_log import MonthlyFileHandler


def at(year, month, day=1):
    return time.mktime((year, month, day, 12, 0, 0, 0, 0, -1))


def write(handler, text, when):
    record = logging.LogRecord('x', logging.INFO, '', 0, text, None, None)
    record.created = when
    handler.emit(record)


@pytest.fixture
def clock(monkeypatch):
    now = {'time': at(2026, 11)}
    monkeypatch.setattr(monthly_log.time, 'time', lambda: now['time'])
    return now


def names(path):
    return sorted(os.listdir(path))


def test_new_file_each_month_and_compression_after_three(tmp_path, clock):
    handler = MonthlyFileHandler(str(tmp_path / 'a.log'))
    for year, month in [(2026, 11), (2026, 12), (2027, 1), (2027, 2), (2027, 3)]:
        write(handler, f'{year}-{month}', at(year, month))
        write(handler, 'second', at(year, month, 20))
    handler.close()
    assert names(tmp_path) == ['a-2026-11.log.gz', 'a-2026-12.log', 'a-2027-01.log', 'a-2027-02.log', 'a.log']
    assert gzip.open(tmp_path / 'a-2026-11.log.gz', 'rt').read() == '2026-11\nsecond\n'
    assert (tmp_path / 'a-2026-12.log').read_text() == '2026-12\nsecond\n'
    assert (tmp_path / 'a.log').read_text() == '2027-3\nsecond\n'


def test_restart_same_month_appends(tmp_path, clock):
    path = tmp_path / 'a.log'
    path.write_text('before\n')
    os.utime(path, (at(2026, 11),) * 2)
    handler = MonthlyFileHandler(str(path))
    write(handler, 'after', at(2026, 11, 2))
    handler.close()
    assert path.read_text() == 'before\nafter\n' and names(tmp_path) == ['a.log']


def test_startup_joins_leftovers_to_existing_month(tmp_path, clock):
    path = tmp_path / 'a.log'
    path.write_text('late\n')
    os.utime(path, (at(2026, 10),) * 2)
    (tmp_path / 'a-2026-10.log').write_text('early\n')
    (tmp_path / 'unrelated-2020-01.log').write_text('keep')
    MonthlyFileHandler(str(path)).close()
    assert (tmp_path / 'a-2026-10.log').read_text() == 'early\nlate\n'
    assert (tmp_path / 'unrelated-2020-01.log').exists()


def test_compressing_onto_existing_archive_keeps_both(tmp_path):
    for text in ('one\n', 'two\n'):
        (tmp_path / 'a.log').write_text(text)
        monthly_log.compress_file(str(tmp_path / 'a.log'))
    assert names(tmp_path) == ['a.log.gz']
    assert gzip.open(tmp_path / 'a.log.gz', 'rt').read() == 'one\ntwo\n'


def test_rotation_failure_does_not_stop_logging(tmp_path, clock, monkeypatch, capsys):
    handler = MonthlyFileHandler(str(tmp_path / 'a.log'))
    write(handler, 'november', at(2026, 11))

    def broken(*args):
        raise OSError('disk problem')
    monkeypatch.setattr(monthly_log.os, 'rename', broken)
    write(handler, 'december', at(2026, 12))
    handler.close()
    assert (tmp_path / 'a.log').read_text() == 'november\ndecember\n'
    assert 'disk problem' in capsys.readouterr().err


def test_split(tmp_path):
    source, out = tmp_path / 'old.log', tmp_path / 'out'
    out.mkdir()
    text = 'orphan\n2026-08-31 23:59:59 ERROR a\nTraceback\n2026-09-01 00:00:00 INFO b\n2026-12-01 00:00:00 INFO c\n'
    source.write_text(text)
    split_log.split_log(str(source), str(out), '2026-12')
    assert names(out) == ['airatoemoncms-2026-08.log.gz', 'airatoemoncms-2026-09.log', 'airatoemoncms-2026-12.log']
    assert gzip.open(out / 'airatoemoncms-2026-08.log.gz', 'rt').read().endswith('a\nTraceback\n')
    assert source.read_text() == text
    with pytest.raises(FileExistsError):
        split_log.split_log(str(source), str(out), '2026-12')


def formatted(text, level=logging.ERROR, error=None, **options):
    info = (type(error), error, None) if error else None
    formatter = OneLineFormatter('%(levelname)s %(message)s', None, **options)
    formatter.hide(['SECRETKEY', None])
    return formatter.format(logging.LogRecord('x', level, '', 0, text, None, info))


def test_entries_are_one_line_without_keys():
    assert formatted('page: <br />\n<b>Fatal</b>\nkey=SECRETKEY') == 'ERROR page: <br /> <b>Fatal</b> key=***'
    # Some errors have no text, so the type has to be kept
    assert formatted('failed: ', error=EOFError()) == 'ERROR failed: [EOFError()]'
    assert formatted('failed', error=ValueError('a\nb')).count('\n') == 0


def test_full_traceback_for_crashes_and_debug():
    assert '\nValueError: x' in formatted('crash', logging.CRITICAL, ValueError('x'))
    assert '\nValueError: x' in formatted('failed', error=ValueError('x'), full_tracebacks=True)
