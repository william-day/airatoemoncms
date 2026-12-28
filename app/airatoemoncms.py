from pyairahome import AiraHome
import requests
import os
import signal
import sqlite3
import sys
import time
import zlib
from importlib.metadata import version
import json
import logging
import yaml

from log_format import OneLineFormatter
from monthly_log import MonthlyFileHandler
from upload_queue import UploadQueue, queue_names, read_reply, upload_form
from uploader import Uploader


VERSION = '2026.12.28'
LOGLEVEL = os.environ.get('AIRATOEMONCMS_LOGLEVEL', 'INFO').upper()
CONFIG_FILEPATH = '/config/airatoemoncms.yml'
LOGS_FILEPATH = '/logs/airatoemoncms.log'
QUEUE_FILEPATH = '/data/upload_queue.sqlite'

# Seconds to wait before reconnecting, doubling after each failure
FIRST_RETRY_WAIT = 5
MAX_RETRY_WAIT = 80

# Seconds for uploads to finish when stopping. Docker allows 20 in total.
STOP_SENDING_AFTER = 2
STOP_WAITING_AFTER = 5

# We don't want to continue heat calcs if heatpump is not running for a while
heatpump_hold_running = 0

logger = logging.getLogger(__name__)


def setup_logging():
    handler = MonthlyFileHandler(LOGS_FILEPATH)
    formatter = OneLineFormatter('%(asctime)s %(levelname)s %(message)s', '%Y-%m-%d %H:%M:%S',
                                 full_tracebacks=LOGLEVEL == 'DEBUG')
    handler.setFormatter(formatter)
    logging.basicConfig(level=LOGLEVEL, handlers=[handler])
    return formatter


def recursive_get(d: dict, keys: list[str]):
    if not keys:
        return d
    if not isinstance(d, dict):
        return None
    key = keys[0]
    if key in d:
        return recursive_get(d[key], keys[1:])
    else:
        return None


def transform_to_emoncms(aira_enriched_state, export_rules):
    emoncms_format = {}
    for dest, source in export_rules.items():
        get_result = recursive_get(aira_enriched_state, source.split('/'))
        if get_result is not None:
            if type(get_result) == bool:
                # convert bool to int for EmonCMS
                emoncms_format[dest] = int(get_result)
            elif type(get_result) == float or type(get_result) == int:
                # only send numeric values
                emoncms_format[dest] = get_result
            else:
                logger.warning(f"Transformation: Skipping non-numeric value {get_result} for {dest} from source path {source}")
        else:
            logger.warning(f"Transformation: Failed to get value for {dest} from source path {source}")
    return emoncms_format


def upload_to_emoncms(aira_enriched_state, destination, export_rules, timestamp=None):
    emoncms_data = transform_to_emoncms(aira_enriched_state, export_rules)
    post_data = upload_form(destination, emoncms_data, timestamp)

    logger.debug(f'Posting to EmonCMS URL: {destination['url']} Data: {dict(post_data, apikey="***")}')
    try:
        x = requests.post(destination['url'], data=post_data, timeout=destination.get('timeout', 5))

        logger.debug(f'EmonCMS response code: {x.status_code} Text: {x.text}')
        if x.status_code != 200 or not read_reply(x.text):
            raise Exception(f"Failed to post to EmonCMS - Response code: {x.status_code} Text: {x.text}")
    except requests.exceptions.RequestException as e:
        raise Exception(f"Failed to post to EmonCMS - Exception: {e}")


def open_upload_queue(config):
    """Returns the queue, or None if retry is off or the queue cannot be used."""
    if config['settings'].get('retry_failed_uploads') is not True:
        return None
    try:
        queue = UploadQueue(QUEUE_FILEPATH)
        logger.info("Failed uploads will be kept and sent again")
        return queue
    except Exception as e:
        logger.error(f"Upload retry is off, could not open the queue: {e!r}")
        return None


def upload_with_retry(queue, name, aira_enriched_state, destination, export_rules, timestamp):
    try:
        queue.upload(name, destination, timestamp, transform_to_emoncms(aira_enriched_state, export_rules))
    except (sqlite3.Error, zlib.error, OSError, ValueError) as e:
        # Trouble with the queue itself must never stop live data
        logger.error(f"Upload queue problem, sending without it: {e!r}")
        upload_to_emoncms(aira_enriched_state, destination, export_rules, int(timestamp))


def start_uploaders(config):
    """One background uploader per destination, by queue name."""
    retry = config['settings'].get('retry_failed_uploads') is True
    if retry:
        # Prepares the file once, before several threads open it
        queue = open_upload_queue(config)
        if queue:
            queue.close()

    def sender(name, destination):
        def open_sender():
            # Opened here because SQLite connections belong to one thread
            queue = open_upload_queue(config)

            def send(timestamp, state):
                export_rules = config['export_rules'][destination['export_rule']]
                if queue:
                    upload_with_retry(queue, name, state, destination, export_rules, timestamp)
                else:
                    upload_to_emoncms(state, destination, export_rules, int(timestamp) if retry else None)
            return send
        return open_sender

    destinations = config['destination']
    return {name: Uploader(d['url'], sender(name, d), keep_all=retry)
            for name, d in zip(queue_names(destinations), destinations)}


def stop_uploaders(uploaders, config):
    """Let uploads finish briefly, then keep whatever is left for the next start."""
    for uploader in uploaders.values():
        uploader.request_stop(STOP_SENDING_AFTER)
    give_up = time.monotonic() + STOP_WAITING_AFTER
    left = {name: u.join(max(0, give_up - time.monotonic())) for name, u in uploaders.items()}
    if not any(left.values()):
        return
    queue = open_upload_queue(config)
    if not queue:
        return
    rules = {name: config['export_rules'][d['export_rule']]
             for name, d in zip(queue_names(config['destination']), config['destination'])}
    try:
        for name, readings in left.items():
            for timestamp, state in readings:
                queue.keep(name, timestamp, transform_to_emoncms(state, rules[name]))
    except Exception as e:
        logger.error(f"Could not keep unsent readings: {e!r}")


def calc_heatpump_heat(deltaT, flowRate):
    heat = deltaT * 4184 * flowRate / 60 # Watts
    return heat


def enrich_state(original_state, dhw_target_temp):
    global heatpump_hold_running

    enriched_state = original_state.copy()

    deltaT = original_state['system_check_state']['sensor_values']['outdoor_unit_supply_temperature'] - original_state['system_check_state']['sensor_values']['outdoor_unit_return_temperature']
    flowRate = original_state['system_check_state']['sensor_values']['flow_meter_1']

    enriched_state['calculated_values'] = {}
    enriched_state['calculated_values']['heating_power'] = calc_heatpump_heat(deltaT, flowRate)

    # In theory the immmersion heater can also do central heating but unlikely
    enriched_state['calculated_values']['immersion_elec'] = 0
    if original_state['system_check_state']['inline_heater_status']['is_active']:
        enriched_state['calculated_values']['immersion_elec'] = original_state['system_check_state']['energy_calculation']['current_electrical_power_w']
        
        # This values means HP generated power to Emoncms. Set to zero when immersion is on
        enriched_state['calculated_values']['heating_power'] = 0
        # approximate that *all* power is going to immersion when on. Emoncms calculates COP with and without immersion
        enriched_state['calculated_values']['non_immersion_elec'] = 0
    else:
        enriched_state['calculated_values']['non_immersion_elec'] = original_state['system_check_state']['energy_calculation']['current_electrical_power_w']

    heatpump_dhw = 0
    heatpump_ch = 0
    # Catch-all to see if heatpump is running for DHW or CH
    # If this fails, might resort to using flow rate > 0
    if original_state['system_check_state']['megmet_status']['requested_state'] or original_state['system_check_state']['megmet_status']['current_operation_mode'] or enriched_state['calculated_values']['immersion_elec']:
        if original_state['system_check_state']['valve_status']['dhw_heating_cooling_valve'] == 'POSITION_DHW':
            heatpump_dhw = 1
        else:
            heatpump_ch = 1
    enriched_state['calculated_values']['heatpump_dhw'] = heatpump_dhw
    enriched_state['calculated_values']['heatpump_ch'] = heatpump_ch
    
    # Simple hold counter to avoid spikes when heatpump stops by P0 is running
    if heatpump_dhw or heatpump_ch:
        heatpump_hold_running = 10
    else:
        heatpump_hold_running -= 1
        if heatpump_hold_running < 0:
            heatpump_hold_running = 0

    # If heatpump not running for 10 scan intervals, zero heating power
    if not heatpump_hold_running:
        enriched_state['calculated_values']['heating_power'] = 0

    # Too lazy to pull this from different BLE call, so just use configured value
    enriched_state['calculated_values']['dhw_target_temperature'] = dhw_target_temp

    return enriched_state


def load_config():
    with open(CONFIG_FILEPATH, 'r') as f:
        return yaml.safe_load(f)


def handle_sigterm(signum, frame):
    # Python ignores SIGTERM by default when it is the container's main process, so
    # "docker stop" would end in a kill that leaves the Bluetooth session open.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    logger.info("Stop requested - disconnecting")
    sys.exit(0)


def safe_disconnect(aira):
    try:
        aira.ble.disconnect()
    except Exception as e:
        logger.warning(f"Error while disconnecting: {e!r}")


def connect_with_backoff(aira, uuid, retries):
    """Connect to the heatpump, waiting longer after each failure. Returns False after all retries."""
    for attempt in range(retries + 1):
        if attempt:
            wait = min(FIRST_RETRY_WAIT * 2 ** (attempt - 1), MAX_RETRY_WAIT)
            logger.warning(f"Connection retry {attempt} of {retries} in {wait} seconds")
            time.sleep(wait)
        # Always release any half-open session before trying again
        safe_disconnect(aira)
        try:
            # Not aira.ble.connect(): that needs a UUID which only the cloud login sets
            if aira.ble.connect_uuid(uuid):
                return True
            logger.error("Failed to connect to AIRA heatpump")
        except Exception as e:
            logger.error(f"Failed to connect to AIRA heatpump with error: {e!r}")
    return False


def run(aira, config):
    settings = config['settings']
    uuid = settings['aira_uuid']
    retries = settings['retries_before_restart']

    logger.info(f"Connecting to AIRA device with UUID: {uuid}")
    if not connect_with_backoff(aira, uuid, retries):
        logger.critical("Failed to connect to Aira device - set SCAN as aira_uuid to scan for devices")
        sys.exit(1)

    logger.info("Connected: Entering upload loop")
    uploaders = start_uploaders(config)
    try:
        read_and_upload(aira, settings, uploaders)
    finally:
        stop_uploaders(uploaders, config)


def read_and_upload(aira, settings, uploaders):
    uuid = settings['aira_uuid']
    retries = settings['retries_before_restart']
    bad_tries = 0
    while True:
        start_scan = time.time()
        try:
            aira_state = aira.ble.get_system_check_state()
            read_time = time.time()
            # default=str to handle any non-serializable objects
            logger.debug(f"AIRA raw data: {json.dumps(aira_state, default=str)}")

            aira_enriched_state = enrich_state(aira_state, settings['dhw_target_temp'])
            # default=str to handle any non-serializable objects
            logger.debug(f"AIRA enriched data: {json.dumps(aira_enriched_state, default=str)}")

            for uploader in uploaders.values():
                uploader.submit(read_time, aira_enriched_state)

            bad_tries = 0

        except Exception as e:
            bad_tries += 1
            logger.warning(f"Exception {e!r} occurred - count of bad tries: {bad_tries}")
            if bad_tries > retries:
                logger.critical("Too many failures - exiting")
                sys.exit(1)

            if not aira.ble.is_connected():
                logger.warning("Bluetooth connection lost - reconnecting")
                if not connect_with_backoff(aira, uuid, retries):
                    logger.critical("Could not reconnect - exiting")
                    sys.exit(1)
                logger.warning("Reconnected")

        # wait until next scan, accounting for time taken to process
        required_wait = settings['scan_interval'] - (time.time() - start_scan)
        if required_wait < 0:
            required_wait = 0
            logger.warning("Processing took longer than scan interval")
        logger.debug(f"Waiting {required_wait} seconds until next scan")
        time.sleep(required_wait)


def main():
    formatter = setup_logging()
    signal.signal(signal.SIGTERM, handle_sigterm)
    logger.info(f"Starting airatoemoncms {VERSION} with pyairahome {version('pyairahome')}")
    try:
        start(formatter)
    except Exception as e:
        # Otherwise the reason would only be in the output of "docker logs"
        logger.critical(f"Stopped by an unexpected error: {e!r}", exc_info=True)
        sys.exit(1)
    finally:
        logger.info("Stopped")


def start(formatter):
    config = load_config()
    formatter.hide(d.get('api_key') for d in config['destination'])

    # Initialize the library
    aira = AiraHome()

    # Difficult to set log level of pyairahome - here appears to mostly work
    logging.getLogger('AiraHome').setLevel(LOGLEVEL)
    logging.getLogger('pyairahome').setLevel(LOGLEVEL)

    # Lazy additional functionality to scan for AIRA devices
    if config['settings']['aira_uuid'] == 'SCAN':
        logger.info("SCAN found in aira_uuid - performing scan and exiting")
        devices = aira.ble.discover(timeout=5)
        logger.info(devices)
        sys.exit(0)

    try:
        run(aira, config)
    finally:
        # Runs on every way out, including "docker stop"
        safe_disconnect(aira)


if __name__ == '__main__':
    main()

