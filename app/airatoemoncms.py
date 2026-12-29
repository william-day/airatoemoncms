"""Reads an Aira heatpump over Bluetooth and uploads the values to Emoncms."""
import json
import logging
import os
import signal
import sys
import time
from importlib.metadata import version

from pyairahome import AiraHome

from calculations import add_calculated_values
from config import ConfigError, load_config
from log_format import OneLineFormatter
from monthly_log import MonthlyFileHandler
from snapshot import Snapshot
from uploader import start_uploaders, stop_uploaders

VERSION = '2026.12.29.2'
LOG_LEVEL = os.environ.get('AIRATOEMONCMS_LOGLEVEL', 'INFO').upper()
CONFIG_PATH = '/config/airatoemoncms.yml'
LOG_PATH = '/logs/airatoemoncms.log'
QUEUE_PATH = '/data/upload_queue.sqlite'
SNAPSHOT_PATH = '/data/heatpump.json'

# Seconds to wait before reconnecting, doubling after each failure
FIRST_RETRY_WAIT = 5
MAX_RETRY_WAIT = 80

# Seconds between reading the less urgent data: target temperature, versions and configuration
STATUS_INTERVAL = 300

logger = logging.getLogger(__name__)


def main():
    formatter = set_up_logging()
    signal.signal(signal.SIGTERM, handle_sigterm)
    logger.info(f"Starting airatoemoncms {VERSION} with pyairahome {version('pyairahome')}")
    try:
        config = load_config(CONFIG_PATH)
        formatter.hide(destination['api_key'] for destination in config['destination'])
        if config['settings']['aira_uuid'] == 'SCAN':
            scan_for_heatpumps()
        else:
            monitor_heatpump(config)
    except ConfigError as e:
        logger.critical(f"Configuration problem: {e}")
        sys.exit(1)
    except Exception as e:
        # Otherwise the reason would only be in the output of "docker logs"
        logger.critical(f"Stopped by an unexpected error: {e!r}", exc_info=True)
        sys.exit(1)
    finally:
        logger.info("Stopped")


def set_up_logging():
    formatter = OneLineFormatter('%(asctime)s %(levelname)s %(message)s', '%Y-%m-%d %H:%M:%S',
                                 full_tracebacks=LOG_LEVEL == 'DEBUG')
    handler = MonthlyFileHandler(LOG_PATH)
    handler.setFormatter(formatter)
    logging.basicConfig(level=LOG_LEVEL, handlers=[handler])
    return formatter


def handle_sigterm(signum, frame):
    # Without a handler, "docker stop" has no effect on the main process of a container
    # until Docker kills it, which leaves the Bluetooth session open.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    logger.info("Stop requested - disconnecting")
    sys.exit(0)


def scan_for_heatpumps():
    logger.info("aira_uuid is SCAN - looking for Aira heatpumps")
    logger.info(f"Found: {AiraHome().ble.discover(timeout=5)}")


def monitor_heatpump(config):
    """Connect, then read and upload until stopped. Always disconnects."""
    settings = config['settings']
    aira = AiraHome()
    try:
        logger.info(f"Connecting to Aira heatpump {settings['aira_uuid']}")
        if not connect_with_backoff(aira, settings):
            logger.critical("Could not connect - set aira_uuid to SCAN to look for heatpumps")
            sys.exit(1)
        logger.info("Connected")
        uploaders = start_uploaders(config, QUEUE_PATH)
        try:
            read_until_stopped(aira, settings, uploaders)
        finally:
            stop_uploaders(uploaders)
    finally:
        disconnect(aira)


class HeatpumpStatus:
    """The data that is only read now and then. Failing to read it is never fatal."""

    def __init__(self, configured_dhw_target):
        self.dhw_target_temp = configured_dhw_target  # until the heatpump reports it
        self._dhw_target_reported = False
        self._snapshot = Snapshot(SNAPSHOT_PATH)
        self._versions = reported_versions(self._snapshot.values('state'))
        self._versions_logged = False
        self._waiting = []
        self._next_round = time.monotonic()

    def update(self, aira):
        """Makes at most one request, so that a scan is never held up by two."""
        if not self._waiting and time.monotonic() >= self._next_round:
            self._waiting = [self._read_state, self._read_configuration]
            self._next_round = time.monotonic() + STATUS_INTERVAL
        if self._waiting:
            read = self._waiting.pop(0)
            try:
                read(aira)
            except Exception as e:
                logger.warning(f"Could not read the heatpump's status or configuration: {e!r}")

    def _read_state(self, aira):
        state = section_of(aira.ble.get_states(), 'state')
        self._snapshot.save('state', state)
        self._use_dhw_target(state.get('target_hot_water_temperature'))
        self._log_versions(reported_versions(state))

    def _read_configuration(self, aira):
        self._snapshot.save('configuration', section_of(aira.ble.get_configuration(), 'config'))

    def _use_dhw_target(self, target):
        # The library reports 0 for anything the heatpump left out
        if not isinstance(target, (int, float)) or not target > 0:
            return
        if not self._dhw_target_reported:
            logger.info(f"Hot water target temperature from the heatpump: {target}")
        elif target != self.dhw_target_temp:
            logger.info(f"Hot water target temperature changed: {self.dhw_target_temp} -> {target}")
        self._dhw_target_reported = True
        self.dhw_target_temp = target

    def _log_versions(self, versions):
        for name, version_now in versions.items():
            before = self._versions.get(name)
            if before and before != version_now:
                logger.warning(f"Heatpump software changed: {name} {before} -> {version_now}")
        if versions and not self._versions_logged:
            logger.info(f"Heatpump software: {', '.join(f'{n} {v}' for n, v in versions.items())}")
            self._versions_logged = True
        self._versions.update(versions)


def section_of(response, name):
    if not response.get(name):
        raise ValueError(f"no {name} in the answer, error: {response.get('error')}")
    return response[name]


def reported_versions(state):
    versions = state.get('versions')
    return {n: v for n, v in versions.items() if v} if isinstance(versions, dict) else {}


def read_until_stopped(aira, settings, uploaders):
    status = HeatpumpStatus(settings['dhw_target_temp'])
    failures = 0
    while True:
        # Not time.time(), which can jump when the clock is corrected
        scan_started = time.monotonic()
        try:
            aira_state = aira.ble.get_system_check_state()
            read_at = time.time()
            state = add_calculated_values(aira_state, status.dhw_target_temp)
            # default=str handles values that JSON does not support
            logger.debug(f"Heatpump state: {json.dumps(state, default=str)}")
            for uploader in uploaders:
                uploader.submit(read_at, state)
            failures = 0
            status.update(aira)
        except Exception as e:
            failures += 1
            logger.warning(f"Reading failed ({failures} in a row): {e!r}")
            if failures > settings['retries_before_restart']:
                logger.critical("Too many failures - exiting")
                sys.exit(1)
            if not aira.ble.is_connected():
                reconnect(aira, settings)

        wait = settings['scan_interval'] - (time.monotonic() - scan_started)
        if wait < 0:
            logger.warning("Processing took longer than scan interval")
        time.sleep(max(0, wait))


def reconnect(aira, settings):
    logger.warning("Bluetooth connection lost - reconnecting")
    if not connect_with_backoff(aira, settings):
        # A new process may succeed where this one cannot. Docker starts it.
        logger.critical("Could not reconnect - exiting")
        sys.exit(1)
    logger.warning("Reconnected")


def connect_with_backoff(aira, settings):
    """Try to connect, waiting longer after each failure. Returns False after all retries."""
    retries = settings['retries_before_restart']
    for attempt in range(retries + 1):
        if attempt:
            wait = min(FIRST_RETRY_WAIT * 2 ** (attempt - 1), MAX_RETRY_WAIT)
            logger.warning(f"Connection retry {attempt} of {retries} in {wait} seconds")
            time.sleep(wait)
        # Always release any half-open session before trying again
        disconnect(aira)
        try:
            # Not aira.ble.connect(): that needs a UUID which only the cloud login sets
            if aira.ble.connect_uuid(settings['aira_uuid']):
                return True
            logger.error("Failed to connect to the heatpump")
        except Exception as e:
            logger.error(f"Failed to connect to the heatpump: {e!r}")
    return False


def disconnect(aira):
    try:
        aira.ble.disconnect()
    except Exception as e:
        logger.warning(f"Error while disconnecting: {e!r}")


if __name__ == '__main__':
    main()
