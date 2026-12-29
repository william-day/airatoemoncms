"""Log file handler that keeps one file per calendar month.

airatoemoncms.log             current month
airatoemoncms-2026-11.log     finished months
airatoemoncms-2026-08.log.gz  months more than KEEP_PLAIN_MONTHS old

Nothing is ever deleted. Housekeeping errors are reported on stderr and never
reach the application.
"""
import gzip
import logging
import os
import re
import shutil
import sys
import time

KEEP_PLAIN_MONTHS = 3


def month_of(timestamp):
    return time.strftime('%Y-%m', time.localtime(timestamp))


def months_between(older, newer):
    older_year, older_month = map(int, older.split('-'))
    newer_year, newer_month = map(int, newer.split('-'))
    return (newer_year - older_year) * 12 + newer_month - older_month


def month_path(log_path, month):
    base, ext = os.path.splitext(log_path)
    return f'{base}-{month}{ext}'


def compress_file(path):
    """Compress path to path.gz, removing the original only once that is safely written."""
    target = path + '.gz'
    partial = target + '.part'
    if os.path.exists(target):
        # Keep what is already archived: gzip files can simply be joined together
        shutil.copyfile(target, partial)
    elif os.path.exists(partial):
        os.remove(partial)
    with open(path, 'rb') as src, gzip.open(partial, 'ab') as dst:
        shutil.copyfileobj(src, dst)
    os.replace(partial, target)
    os.remove(path)


def compress_old_logs(log_path, current_month):
    directory = os.path.dirname(log_path) or '.'
    base, ext = os.path.splitext(os.path.basename(log_path))
    pattern = re.compile(re.escape(base) + r'-(\d{4}-(?:0[1-9]|1[0-2]))' + re.escape(ext))
    for name in sorted(os.listdir(directory)):
        match = pattern.fullmatch(name)
        if match and months_between(match.group(1), current_month) > KEEP_PLAIN_MONTHS:
            compress_file(os.path.join(directory, name))


class MonthlyFileHandler(logging.FileHandler):
    def __init__(self, filename):
        self._month = month_of(time.time())
        try:
            # The file may have been left over from an earlier month
            if os.path.exists(filename) and os.path.getsize(filename):
                self._archive(filename, month_of(os.path.getmtime(filename)))
            compress_old_logs(filename, self._month)
        except Exception as e:
            self._complain(e)
        super().__init__(filename)

    @staticmethod
    def _complain(error):
        print(f'Log rotation failed: {error!r}', file=sys.stderr)

    def _archive(self, filename, file_month):
        if file_month >= self._month:
            return
        target = month_path(filename, file_month)
        if os.path.exists(target):
            with open(filename, 'rb') as src, open(target, 'ab') as dst:
                shutil.copyfileobj(src, dst)
            os.remove(filename)
        else:
            os.rename(filename, target)

    def emit(self, record):
        month = month_of(record.created)
        if month > self._month:
            finished, self._month = self._month, month
            try:
                self.close()
                if os.path.exists(self.baseFilename):
                    self._archive(self.baseFilename, finished)
                compress_old_logs(self.baseFilename, month)
            except Exception as e:
                self._complain(e)
            # close() marks the handler as closed, so reopen the file explicitly
            try:
                self.stream = self._open()
            except Exception as e:
                self._complain(e)
        super().emit(record)
