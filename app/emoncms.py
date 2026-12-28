"""Everything specific to Emoncms: choosing the values and posting them."""
import json
import logging
import math

import requests

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 5  # seconds


class RetryLater(Exception):
    """The server could not be reached or did not give a proper answer."""


class NotAuthorised(Exception):
    """The API key was refused. The readings themselves may be fine."""


class Rejected(Exception):
    """The server will never accept this data."""


def find_value(state, path):
    """Look up a path such as 'system_check_state/sensor_values/flow_meter_1'. None if not found."""
    for key in path.split('/'):
        if not isinstance(state, dict) or key not in state:
            return None
        state = state[key]
    return state


def select_values(state, export_rules):
    """Returns {input name: number} for the values named in the export rules."""
    values = {}
    for input_name, path in export_rules.items():
        value = find_value(state, path)
        if value is None:
            logger.warning(f"No value found for {input_name} at {path}")
        elif isinstance(value, bool):
            values[input_name] = int(value)
        elif isinstance(value, (int, float)) and math.isfinite(value):
            values[input_name] = value
        else:
            logger.warning(f"Skipping {input_name}: {value} at {path} is not a number")
    return values


def read_reply(text):
    """True if Emoncms accepted the data, False if it refused it, None if it is not a proper answer.

    The status code is not enough. Emoncms refuses bad data with status 200, and while
    starting up it sends PHP error pages with status 200 as well.
    """
    if text.strip().strip('"') == 'ok':
        return True
    try:
        reply = json.loads(text)
    except ValueError:
        return None
    success = reply.get('success') if isinstance(reply, dict) else None
    return success if isinstance(success, bool) else None


def post_reading(destination, values, timestamp=None):
    """Post one reading. Without a timestamp, Emoncms uses the time it arrives.

    Every upload must go through here, so that input names always match. The field must be
    "fulljson": Emoncms does not read the older "data" field as JSON, and keeps the space
    after each comma as part of the input name (emoncms issue 641).
    """
    form = {'node': destination['group'], 'fulljson': json.dumps(values)}
    if timestamp is not None:
        form['time'] = timestamp
    logger.debug(f"Posting to {destination['url']}: {form}")
    try:
        response = requests.post(destination['url'], data={**form, 'apikey': destination['api_key']},
                                 timeout=destination.get('timeout', DEFAULT_TIMEOUT))
    except requests.exceptions.RequestException as e:
        raise RetryLater(str(e))

    status, reply = response.status_code, read_reply(response.text)
    result = f"Response code: {status} Text: {response.text.strip()[:200]}"
    logger.debug(result)
    if status == 200 and reply is True:
        return
    if status in (401, 403):
        raise NotAuthorised(result)
    # Only give up on a reading if Emoncms itself clearly refused it. Anything else,
    # such as an error page, may be temporary.
    if status in (400, 413, 422) or (status == 200 and reply is False):
        raise Rejected(result)
    raise RetryLater(result)
