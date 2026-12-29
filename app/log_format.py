"""Log format: one line per entry, without API keys."""
import logging
import traceback


class OneLineFormatter(logging.Formatter):
    """Keeps every entry on one line.

    Tracebacks are shortened to the error itself, except for the app's own crashes
    (critical) and when full_tracebacks is set.
    """

    def __init__(self, fmt, datefmt, full_tracebacks=False):
        super().__init__(fmt, datefmt)
        self._full_tracebacks = full_tracebacks
        self._secrets = []

    def hide(self, secrets):
        self._secrets = [str(s) for s in secrets if s]

    def format(self, record):
        record.message = ' '.join(record.getMessage().split())
        record.asctime = self.formatTime(record, self.datefmt)
        line = self.formatMessage(record)
        if record.exc_info and record.exc_info[0]:
            if self._full_tracebacks or record.levelno >= logging.CRITICAL:
                line += '\n' + ''.join(traceback.format_exception(*record.exc_info)).rstrip()
            else:
                line += f' [{" ".join(repr(record.exc_info[1]).split())}]'
        for secret in self._secrets:
            line = line.replace(secret, '***')
        return line
