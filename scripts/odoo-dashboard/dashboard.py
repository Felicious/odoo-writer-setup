#!/usr/bin/env python3
"""The Odoo dashboard: a web page to start, stop and open the local Odoo versions.

    python3 dashboard.py            then open http://odoo.localhost (or http://127.0.0.1:8060)

It serves dashboard.html and a small JSON API, on 127.0.0.1 only, and does every action through
instances.py, the same code that Claude uses. Start and Stop run in the background, one action
per version at a time; the page asks for the status every few seconds.

Only the page itself can use the API: requests must be addressed to the dashboard (Host header,
against DNS rebinding) and carry the X-Odoo-Dashboard header, which other websites can't send
without the browser asking the dashboard first (and it never says yes).
"""

import argparse
import json
import sys
import threading
import time
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import instances  # noqa: E402
from odoo_versions import Stop  # noqa: E402

ACTIONS = ('start', 'stop')
INSTALLED_CACHE_SECONDS = 30


class Dashboard:
    """The state behind the page: which version is busy with what, and the last error of each."""

    def __init__(self, workspace):
        self.workspace = workspace
        self.lock = threading.Lock()
        self.busy = {}       # version -> action running now
        self.errors = {}     # version -> message of the last failed action
        self.installed = {}  # version -> (checked at, installed?)

    def config(self):
        config = instances.load_config(self.workspace)
        instances.sync_addresses(config)
        return config

    def is_installed(self, inst):
        checked, value = self.installed.get(inst.version, (0, False))
        if time.monotonic() - checked > INSTALLED_CACHE_SECONDS:
            value = inst.is_installed()
            self.installed[inst.version] = (time.monotonic(), value)
        return value

    def status(self):
        rows = []
        for entry in self.config()['versions']:
            inst = instances.Instance(self.workspace, entry)
            if inst.archived:
                state = 'archived'
            elif inst.pid():
                state = 'running' if instances.answers(inst.port) else 'starting'
            elif not self.is_installed(inst):
                state = 'not installed'
            else:
                state = 'stopped'
            with self.lock:
                busy, error = self.busy.get(inst.version), self.errors.get(inst.version)
            rows.append({'version': inst.version, 'port': inst.port, 'url': inst.status_url(),
                         'state': state, 'busy': busy, 'error': error, 'log': str(inst.log_file)})
        return {'versions': rows}

    def run(self, action, version):
        """Start an action in the background. Returns an error message, or None."""
        config = self.config()
        try:
            inst = instances.find(self.workspace, config, version)
        except Stop as error:
            return str(error)
        with self.lock:
            if version in self.busy:
                return f'{version} is busy: {self.busy[version]}.'
            self.busy[version] = action
            self.errors.pop(version, None)
        threading.Thread(target=self._run, args=(inst, action), daemon=True).start()
        return None

    def _run(self, inst, action):
        try:
            getattr(inst, action)()
        except Stop as error:
            with self.lock:
                self.errors[inst.version] = str(error)
        except Exception:  # noqa: BLE001 - show any failure on the page instead of losing it
            traceback.print_exc()
            with self.lock:
                self.errors[inst.version] = f'{action} failed unexpectedly. See the dashboard log.'
        finally:
            with self.lock:
                self.busy.pop(inst.version, None)
            self.installed.pop(inst.version, None)


def make_handler(dashboard, port):
    allowed_hosts = {'odoo.localhost', f'127.0.0.1:{port}', f'localhost:{port}'}

    class Handler(BaseHTTPRequestHandler):
        server_version = 'OdooDashboard'

        def send_body(self, status, body, content_type):
            data = body.encode()
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.end_headers()
            self.wfile.write(data)

        def send_json(self, status, value):
            self.send_body(status, json.dumps(value), 'application/json')

        def host_ok(self):
            if self.headers.get('Host', '') in allowed_hosts:
                return True
            self.send_json(HTTPStatus.FORBIDDEN, {'error': 'Open the dashboard at http://odoo.localhost.'})
            return False

        def do_GET(self):
            if not self.host_ok():
                return
            if self.path == '/':
                self.send_body(HTTPStatus.OK, (HERE / 'dashboard.html').read_text(), 'text/html; charset=utf-8')
            elif self.path == '/api/status':
                try:
                    self.send_json(HTTPStatus.OK, dashboard.status())
                except Stop as error:
                    self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {'error': str(error)})
            else:
                self.send_json(HTTPStatus.NOT_FOUND, {'error': 'Not found.'})

        def do_POST(self):
            if not self.host_ok():
                return
            if self.headers.get('X-Odoo-Dashboard') != '1':
                self.send_json(HTTPStatus.FORBIDDEN, {'error': 'Use the dashboard page.'})
                return
            parts = self.path.strip('/').split('/')
            if len(parts) != 3 or parts[0] != 'api' or parts[1] not in ACTIONS:
                self.send_json(HTTPStatus.NOT_FOUND, {'error': 'Not found.'})
                return
            error = dashboard.run(parts[1], parts[2])
            if error:
                self.send_json(HTTPStatus.CONFLICT, {'error': error})
            else:
                self.send_json(HTTPStatus.ACCEPTED, {'ok': True})

        def do_OPTIONS(self):
            # Never allow other websites (CORS preflight): no Access-Control-Allow-* headers.
            self.send_json(HTTPStatus.FORBIDDEN, {'error': 'Use the dashboard page.'})

        def log_message(self, fmt, *args):
            if '/api/status' not in (args[0] if args else ''):
                sys.stderr.write(f'{self.log_date_time_string()} {fmt % args}\n')

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--workspace', type=Path, default=Path.home() / 'Documents' / 'odoo')
    parser.add_argument('--port', type=int, help='default: dashboard_port in instances.json (8060)')
    args = parser.parse_args()
    workspace = args.workspace.expanduser().resolve()
    try:
        dashboard = Dashboard(workspace)
        port = args.port or dashboard.config()['dashboard_port']
    except Stop as error:
        sys.exit(f'ERROR: {error}')
    if instances.port_in_use(port):
        sys.exit(f'ERROR: port {port} is already used. Is the dashboard already running?')
    server = ThreadingHTTPServer(('127.0.0.1', port), make_handler(dashboard, port))
    print(f'Odoo dashboard: http://odoo.localhost (or http://127.0.0.1:{port})', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
