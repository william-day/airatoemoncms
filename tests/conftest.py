import json
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(ROOT, 'app'))
sys.path.insert(0, os.path.join(ROOT, 'tools'))


class FakeEmoncms:
    """Behaves like Emoncms input/post and input/bulk."""

    def __init__(self):
        self.readings = []   # (time, node, values) in arrival order
        self.requests = []   # (path, form)
        self.status = 200    # anything else is returned for every request
        self.max_items = None
        self.poison = None   # a time that is always refused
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

    def handle(self, path, form):
        self.requests.append((path, form))
        if self.status != 200:
            return self.status, 'problem'
        if path.endswith('/bulk'):
            items = json.loads(form['data'])
            if self.max_items and len(items) > self.max_items:
                return 504, 'too slow'
            new = [(int(form['time']) + i[0], i[1], i[2]) for i in items]
        else:
            new = [(int(form.get('time', 0)), form['node'], json.loads(form['data']))]
        if any(t == self.poison for t, _, _ in new):
            return (400 if path.endswith('/bulk') else 200), '{"success": false, "message": "Format error"}'
        self.readings += new
        return 200, 'ok'

    @property
    def times(self):
        return [r[0] for r in self.readings]

    def destination(self, **extra):
        return {'url': self.url, 'group': 'AiraHeatPump', 'api_key': 'SECRETKEY', 'export_rule': 'r', 'timeout': 2, **extra}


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
