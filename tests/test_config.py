import os

import pytest
import yaml

from config import ConfigError, check_config, load_config
from conftest import ROOT

GOOD = """
settings: {aira_uuid: x, dhw_target_temp: 50, scan_interval: 10, retries_before_restart: 0}
destination:
  - {url: http://e/input/post, api_key: SECRETKEY, group: g, export_rule: minimal}
export_rules:
  minimal: {a: b/c}
"""


def load(tmp_path, text):
    path = tmp_path / 'config.yml'
    path.write_text(text)
    return load_config(str(path))


def test_good_config(tmp_path):
    assert load(tmp_path, GOOD)['settings']['retries_before_restart'] == 0


@pytest.mark.parametrize('old, new, message', [
    ('export_rule: minimal', 'export_rule: minimul', 'uses export_rule "minimul", which does not exist. Available: minimal'),
    ('scan_interval: 10, ', '', '"scan_interval" is missing from settings'),
    ('api_key: SECRETKEY, ', '', '"api_key" is missing from destination 1'),
    ('export_rules:', 'export_rulez:', 'section "export_rules" is missing'),
    ('destination:\n  - ', 'destination:\n    ', 'section "destination" is missing, empty or not'),
    ('settings: {', 'settings: {{', 'not valid YAML'),
])
def test_mistakes_are_explained_without_the_key(tmp_path, old, new, message):
    assert old in GOOD
    with pytest.raises(ConfigError) as e:
        load(tmp_path, GOOD.replace(old, new))
    assert message in str(e.value) and 'SECRETKEY' not in str(e.value)


def test_missing_and_empty_file(tmp_path):
    with pytest.raises(ConfigError, match='does not exist'):
        load_config(str(tmp_path / 'none.yml'))
    with pytest.raises(ConfigError, match='empty'):
        load(tmp_path, '')
    with pytest.raises(ConfigError):
        check_config([])


def test_rollback_runs_like_the_normal_compose_file():
    def service(name):
        with open(os.path.join(ROOT, name)) as f:
            return yaml.safe_load(f)['services']['app']
    normal, rollback = service('docker-compose.yml'), service('docker-compose.rollback.yml')
    del normal['build'], rollback['image']
    assert normal == rollback
