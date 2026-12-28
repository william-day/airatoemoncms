"""Loads the configuration file and checks it before anything starts."""
import yaml

REQUIRED_SETTINGS = ('aira_uuid', 'dhw_target_temp', 'scan_interval', 'retries_before_restart')
REQUIRED_FOR_DESTINATION = ('url', 'api_key', 'group', 'export_rule')


class ConfigError(Exception):
    """The configuration needs correcting. The text says what is wrong."""


def load_config(path):
    try:
        with open(path) as f:
            config = yaml.safe_load(f)
    except FileNotFoundError:
        raise ConfigError(f'{path} does not exist')
    except yaml.YAMLError as e:
        raise ConfigError(f'{path} is not valid YAML: {e}')
    check_config(config)
    return config


def check_config(config):
    if not isinstance(config, dict):
        raise ConfigError('the file is empty or not in the expected format')
    for section, kind in (('settings', dict), ('destination', list), ('export_rules', dict)):
        if not isinstance(config.get(section), kind) or not config[section]:
            raise ConfigError(f'section "{section}" is missing, empty or not in the expected format')

    for name in REQUIRED_SETTINGS:
        if config['settings'].get(name) is None:
            raise ConfigError(f'"{name}" is missing from settings')

    for number, destination in enumerate(config['destination'], 1):
        if not isinstance(destination, dict):
            raise ConfigError(f'destination {number} is not in the expected format')
        for name in REQUIRED_FOR_DESTINATION:
            if not destination.get(name):
                raise ConfigError(f'"{name}" is missing from destination {number}')
        rule = destination['export_rule']
        if not isinstance(config['export_rules'].get(rule), dict):
            raise ConfigError(f'destination {number} uses export_rule "{rule}", which does not exist. '
                              f'Available: {", ".join(map(str, config["export_rules"]))}')
