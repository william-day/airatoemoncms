import json
import os
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

import clean_input_names as tool


class Server:
    """input/list, input/set, input/delete, feed/list and feed/set, as in Emoncms."""

    def __init__(self):
        self.inputs = {}
        self.feeds = {}
        self.changes = 0
        self.fail_at = None
        self.uploading = False
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                assert self.headers['Authorization'] == 'Bearer SECRETKEY' and 'SECRETKEY' not in self.path
                body = json.dumps(fake.handle(url.path, dict(urllib.parse.parse_qsl(url.query)))).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.http.server_port}'
        threading.Thread(target=self.http.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()

    def add(self, name, processes='', node='AiraHeatPump'):
        key = str(len(self.inputs) + 1)
        self.inputs[key] = {'id': key, 'nodeid': node, 'name': name, 'processList': processes, 'time': 1}

    def handle(self, path, query):
        if path == '/input/list.json':
            if self.uploading:
                self.inputs['1']['time'] += 10
            return list(self.inputs.values())
        if path == '/feed/list.json':
            return list(self.feeds.values())
        self.changes += 1
        if self.changes == self.fail_at:
            return {'success': False, 'message': 'broken'}
        if path == '/input/delete.json':
            del self.inputs[query['inputid']]
        elif path == '/input/set.json':
            self.inputs[query['inputid']]['name'] = json.loads(query['fields'])['name']
        elif path == '/feed/set.json':
            self.feeds[query['id']]['name'] = json.loads(query['fields'])['name'].strip()
        else:
            raise AssertionError(path)
        return {'success': True}

    def names(self):
        return {k: v['name'] for k, v in self.inputs.items()}


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(tool, 'SETTLE_SECONDS', 0)
    s = Server()
    s.add('elec', '1:1')
    s.add(' heat', '1:2,4:3')
    s.add(' cop', '1:3,12:2')
    s.add(' unused')
    s.add('heat')
    s.add('cop')
    s.add('unused')
    s.add(' other', '1:9', node='SomethingElse')
    s.feeds = {'1': {'id': '1', 'tag': 'AiraHeatPump', 'name': 'elec'},
               '2': {'id': '2', 'tag': 'AiraHeatPump', 'name': ' heat'},
               '9': {'id': '9', 'tag': 'other', 'name': ' other'}}
    yield s
    s.http.shutdown()
    s.http.server_close()


@pytest.fixture
def run(server, tmp_path):
    config = tmp_path / 'config.yml'
    config.write_text(yaml.safe_dump({'destination': [
        {'url': 'https://emoncms.org/input/post', 'group': 'AiraHeatPump', 'api_key': 'CLOUDKEY'},
        {'url': server.url + '/input/post', 'group': 'AiraHeatPump', 'api_key': 'SECRETKEY'}]}))
    backups = tmp_path / 'backups'
    return lambda *args: tool.main(['--config', str(config), '--backup-dir', str(backups), *args])


CLEAN = {'1': 'elec', '2': 'heat', '3': 'cop', '4': 'unused', '8': ' other'}


def backup_file(tmp_path):
    files = sorted((tmp_path / 'backups').iterdir())
    assert os.stat(files[0]).st_mode & 0o777 == 0o600
    assert 'KEY' not in files[0].read_text()
    return str(files[0])


def test_dry_run_changes_nothing(run, server, capsys):
    assert run() == 0
    assert server.changes == 0
    out = capsys.readouterr().out
    assert '3 unused inputs would be deleted: 5, 6, 7' in out and 'SECRETKEY' not in out


def test_apply_undo_and_repeat(run, server, tmp_path, capsys):
    before = {k: v['processList'] for k, v in server.inputs.items() if k in CLEAN}
    assert run('--apply') == 0
    assert server.names() == CLEAN
    assert {k: v['processList'] for k, v in server.inputs.items()} == before
    assert [f['name'] for f in server.feeds.values()] == ['elec', 'heat', ' other']
    changes = server.changes
    assert run('--apply') == 0
    assert server.changes == changes and 'Nothing to do' in capsys.readouterr().out
    assert run('--undo', backup_file(tmp_path)) == 0
    assert server.names() == {'1': 'elec', '2': ' heat', '3': ' cop', '4': ' unused', '8': ' other'}


@pytest.mark.parametrize('fail_at', range(1, 8))
def test_failure_part_way_stops_and_can_be_repeated(run, server, fail_at, capsys):
    server.fail_at = fail_at
    assert run('--apply') == 1
    assert server.changes == fail_at
    assert 'STOPPED' in capsys.readouterr().err
    assert run('--apply') == 0
    assert server.names() == CLEAN


def test_stops_if_a_stray_is_in_use(run, server):
    server.inputs['5']['processList'] = '1:7'
    assert run('--apply') == 1
    assert server.changes == 0


def test_stops_if_the_app_is_still_running(run, server, capsys):
    server.uploading = True
    assert run('--apply') == 1
    assert server.changes == 0 and 'Stop airatoemoncms first' in capsys.readouterr().err


def test_stops_on_feed_name_clash(run, server):
    server.feeds['1']['name'] = 'heat'
    assert run('--apply') == 1
    assert server.changes == 0
