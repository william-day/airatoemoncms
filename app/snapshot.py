"""Keeps the latest state and configuration of the heatpump in a JSON file."""
import json
import logging
import os
from datetime import datetime

logger = logging.getLogger(__name__)


class Snapshot:
    """One file with a section per kind of data, each with the time it was read.

    A section that cannot be read keeps its last good values and their time.
    """

    def __init__(self, path):
        self._path = path
        self._write_failed = False
        self._sections = self._load()

    def values(self, section):
        """The last known values of a section, or an empty dict."""
        content = self._sections.get(section)
        values = content.get('values') if isinstance(content, dict) else None
        return values if isinstance(values, dict) else {}

    def save(self, section, values):
        """Never raises: trouble with this file must not stop the readings."""
        self._sections[section] = {
            'read_at': datetime.now().astimezone().isoformat(timespec='seconds'),
            'values': values,
        }
        temporary = f'{self._path}.tmp'
        try:
            # Replacing the file in one step means that it is never seen half-written
            with open(temporary, 'w') as f:
                json.dump(self._sections, f, indent=2, default=str)  # default=str for dates
            os.replace(temporary, self._path)
            self._write_failed = False
        except Exception as e:
            if not self._write_failed:
                logger.warning(f"Could not write {self._path}: {e!r}")
            self._write_failed = True

    def _load(self):
        try:
            with open(self._path) as f:
                sections = json.load(f)
            return sections if isinstance(sections, dict) else {}
        except FileNotFoundError:
            return {}
        except Exception as e:
            logger.warning(f"Ignoring the contents of {self._path}: {e!r}")
            return {}
