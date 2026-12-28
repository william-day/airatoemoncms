import json
import os
import re
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(ROOT, 'app'))
sys.path.insert(0, os.path.join(ROOT, 'tools'))


class FakeEmoncms:
    """Behaves like Emoncms input/post."""

    def __init__(self):
        self.readings = []   # (time, node, values) in arrival order
        self.requests = []   # (path, form)
        self.status = 200    # anything else is returned for every request
        self.page = None     # sent with status 200 instead of a proper answer
        self.poison = None   # a time that is always refused
        self.trims_names = False  # emoncms.org strips spaces from names, a local Emoncms does not
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length'])).decode()
                form = dict(urllib.parse.parse_qsl(body))
                status, text = fake.handle(self.path, form)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(text.encode())

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}/input/post'
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()

    def parse_post(self, data):
        # Same steps as input_methods.php. It does not parse JSON, so the space after
        # each comma ends up in the input name: "a", " b", " c"
        values = {}
        for pair in re.sub(r'[^\w\s\-.:,]', '', data).split(','):
            name, value = pair.split(':')
            values[name.strip() if self.trims_names else name] = float(value)
        return values

    def handle(self, path, form):
        self.requests.append((path, form))
        if self.status != 200:
            return self.status, 'problem'
        if self.page is not None:
            return 200, self.page
        full = 'fulljson' in form
        values = json.loads(form['fulljson']) if full else self.parse_post(form['data'])
        new = [(int(form.get('time', 0)), form['node'], values)]
        if any(t == self.poison for t, _, _ in new):
            return 200, '{"success": false, "message": "Format error"}'
        self.readings += new
        return 200, '{"success": true}' if full else 'ok'

    @property
    def times(self):
        return [r[0] for r in self.readings]

    def destination(self, **extra):
        return {'url': self.url, 'group': 'AiraHeatPump', 'api_key': 'SECRETKEY', 'export_rule': 'r', 'timeout': 10, **extra}


@pytest.fixture
def emoncms():
    fake = FakeEmoncms()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def emoncms2():
    fake = FakeEmoncms()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()
