#!/usr/bin/env python3
"""The Odoo dashboard: a web page to start, stop, open and reset the local Odoo versions, install
apps on them, and save and restore snapshots of their databases.

    python3 dashboard.py            then open http://odoo.localhost (or http://127.0.0.1:8060)

Once a day (and when it starts), it adds the saas versions that are newer than those on the list.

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

MAX_BODY = 16 * 1024


def text(params, key, default=''):
    value = params.get(key, default)
    if not isinstance(value, str):
        raise Stop(f'{key} must be text.')
    return value


def flag(params, key, default=None):
    value = params.get(key, default)
    if value is not None and not isinstance(value, bool):
        raise Stop(f'{key} must be true or false.')
    return value


def names(params):
    apps = params.get('apps')
    if not isinstance(apps, list) or not all(isinstance(a, str) for a in apps):
        raise Stop('apps must be a list of app names.')
    return apps


# Each action: what it does, and the message shown when it worked.
ACTIONS = {
    'install': (lambda inst, p: inst.install(inst.apps, flag(p, 'demo', True)), 'Installed.'),
    'update': (lambda inst, p: inst.update(), 'Updated to the latest code.'),
    'archive': (lambda inst, p: inst.archive(), None),
    'unarchive': (lambda inst, p: inst.unarchive(), 'Unarchived.'),
    'hide': (lambda inst, p: inst.hide(), None),
    'show': (lambda inst, p: inst.show(), None),
    'move-to-newer': (lambda inst, p: instances.move_to_newer(inst.workspace, inst.version), None),
    'start': (lambda inst, p: inst.start(), None),
    'stop': (lambda inst, p: inst.stop(), None),
    'apps': (lambda inst, p: inst.install_apps(names(p)), 'Apps installed.'),
    'reset': (lambda inst, p: inst.reset(keep_apps=flag(p, 'keep_apps', True), demo=flag(p, 'demo')), 'Reset done.'),
    'snapshot': (lambda inst, p: inst.save_snapshot(text(p, 'label')), 'Snapshot saved.'),
    'restore': (lambda inst, p: inst.restore_snapshot(text(p, 'id')), 'Snapshot restored.'),
    'delete-snapshot': (lambda inst, p: inst.delete_snapshot(text(p, 'id')), 'Snapshot deleted.'),
}
INSTALLED_CACHE_SECONDS = 30
CHECK_NEW_EVERY = 24 * 3600


class Dashboard:
    """The state behind the page: which version is busy with what, and the last error of each."""

    def __init__(self, workspace):
        self.workspace = workspace
        self.lock = threading.Lock()
        self.busy = {}       # version -> action running now
        self.errors = {}     # version -> message of the last failed action
        self.done = {}       # version -> message of the last action that worked
        self.installed = {}  # version -> (checked at, installed?)
        self.users = {}      # version -> (PID of its Odoo, users Open can log in as)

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

    def open_urls(self, inst):
        """Open links per user, read once per run of Odoo (Reset, Restore and Apps restart it)."""
        pid = inst.pid()
        cached_pid, users = self.users.get(inst.version, (None, []))
        if cached_pid != pid:
            try:
                users = inst.login_users()
            except Stop:
                users = ['admin']
            self.users[inst.version] = (pid, users)
        return {user: inst.open_url(user) for user in users}

    def status(self):
        rows = []
        config = self.config()
        for entry in config['versions']:
            inst = instances.Instance(self.workspace, entry)
            if inst.archived:
                state = 'archived'
            elif inst.hidden:
                state = 'hidden'
            elif inst.pid():
                state = 'running' if instances.answers(inst.port) else 'starting'
            elif not self.is_installed(inst):
                state = 'not installed'
            else:
                state = 'stopped'
            with self.lock:
                busy, error, done = (self.busy.get(inst.version), self.errors.get(inst.version),
                                     self.done.get(inst.version))
            rows.append({'version': inst.version, 'port': inst.port, 'url': inst.status_url(),
                         'open_url': inst.open_url() if state == 'running' else None,
                         'open_urls': self.open_urls(inst) if state == 'running' else {},
                         'state': state, 'busy': busy, 'error': error, 'done': done,
                         'log': str(inst.log_file), 'apps': inst.apps, 'demo': inst.demo,
                         'unstable': instances.is_unstable(inst.version),
                         'archive_snapshot': entry.get('archive_snapshot') if inst.archived else None,
                         'newer': instances.newer_saas(config, inst.version) if state not in ('archived', 'hidden') else None})
        tests = instances.list_tests(self.workspace)
        with self.lock:
            for test in tests:
                test['busy'] = self.busy.get(test['id'])
                test['error'] = self.errors.get(test['id'])
        return {'versions': rows, 'tests': tests, 'test_apps': config.get('test_apps')}

    def add_version(self, version):
        instances.add_version(self.workspace, version)
        with self.lock:
            self.done[version] = 'Added. Install it to use it.'

    def check_new_versions(self):
        try:
            added = instances.check_new_versions(self.workspace)
        except Stop as error:
            print(f'Could not check for new versions: {error}', file=sys.stderr, flush=True)
            return
        with self.lock:
            for version in added:
                self.done[version] = 'New version, added automatically. Install it to use it.'
        if added:
            print(f'Added new versions: {", ".join(added)}', flush=True)

    def check_new_versions_daily(self):
        while True:
            self.check_new_versions()
            time.sleep(CHECK_NEW_EVERY)

    def stop_test(self, test_id):
        """Stop and delete a quick test in the background."""
        with self.lock:
            if test_id in self.busy:
                return f'{test_id} is busy.'
            self.busy[test_id] = 'stop'

        def stop():
            try:
                instances.stop_test(self.workspace, test_id)
            except Stop as error:
                with self.lock:
                    self.errors[test_id] = str(error)
            finally:
                with self.lock:
                    self.busy.pop(test_id, None)
        threading.Thread(target=stop, daemon=True).start()
        return None

    def set_test_apps(self, apps):
        """Save the apps of the quick test templates, and rebuild the templates that exist."""
        apps = instances.set_test_apps(self.workspace, apps)

        def rebuild():
            for entry in self.config()['versions']:
                inst = instances.Instance(self.workspace, entry)
                if entry.get('archived') or not inst.template().is_managed():
                    continue  # no template yet: the first quick test builds it
                with self.lock:
                    if inst.version in self.busy:
                        continue
                    self.busy[inst.version] = 'template'
                try:
                    instances.build_template(inst, apps)
                except Stop as error:
                    with self.lock:
                        self.errors[inst.version] = f'Rebuilding the quick test template failed: {error}'
                finally:
                    with self.lock:
                        self.busy.pop(inst.version, None)
        threading.Thread(target=rebuild, daemon=True).start()
        return apps

    def app_choices(self):
        """The apps to choose from: those of the first installed version (20.0 first in the list)."""
        for entry in self.config()['versions']:
            inst = instances.Instance(self.workspace, entry)
            if not entry.get('archived') and self.is_installed(inst):
                return instances.shown_apps(inst.list_apps())
        raise Stop('Install a version first.')

    def instance(self, version):
        return instances.find(self.workspace, self.config(), version)

    def run(self, action, version, params=None):
        """Start an action in the background. Returns an error message, or None."""
        try:
            inst = self.instance(version)
        except Stop as error:
            return str(error)
        with self.lock:
            if version in self.busy:
                return f'{version} is busy: {self.busy[version]}.'
            self.busy[version] = action
            self.errors.pop(version, None)
            self.done.pop(version, None)
        threading.Thread(target=self._run, args=(inst, action, params or {}), daemon=True).start()
        return None

    def _run(self, inst, action, params):
        do, message = ACTIONS[action]
        try:
            do(inst, params)
            if message:
                with self.lock:
                    self.done[inst.version] = message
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
            elif self.path == '/api/app-choices':
                try:
                    self.send_json(HTTPStatus.OK, dashboard.app_choices())
                except Stop as error:
                    self.send_json(HTTPStatus.CONFLICT, {'error': str(error)})
            elif self.path.startswith(('/api/apps/', '/api/snapshots/')):
                _, _, what, version = self.path.split('/', 3)
                try:
                    inst = dashboard.instance(version)
                    result = instances.shown_apps(inst.list_apps()) if what == 'apps' else inst.snapshots()
                    self.send_json(HTTPStatus.OK, result)
                except Stop as error:
                    self.send_json(HTTPStatus.CONFLICT, {'error': str(error)})
            else:
                self.send_json(HTTPStatus.NOT_FOUND, {'error': 'Not found.'})

        def do_POST(self):
            if not self.host_ok():
                return
            if self.headers.get('X-Odoo-Dashboard') != '1':
                self.send_json(HTTPStatus.FORBIDDEN, {'error': 'Use the dashboard page.'})
                return
            parts = self.path.strip('/').split('/')
            is_add = parts == ['api', 'add-version']
            is_global = is_add or parts == ['api', 'test-apps'] or parts[:2] == ['api', 'test-stop']
            if not is_global and (len(parts) != 3 or parts[0] != 'api' or parts[1] not in ACTIONS):
                self.send_json(HTTPStatus.NOT_FOUND, {'error': 'Not found.'})
                return
            try:
                length = int(self.headers.get('Content-Length') or 0)
                if length > MAX_BODY:
                    raise ValueError
                params = json.loads(self.rfile.read(length) or b'{}')
                if not isinstance(params, dict):
                    raise ValueError
            except ValueError:
                self.send_json(HTTPStatus.BAD_REQUEST, {'error': 'The request is not valid JSON.'})
                return
            if is_global:
                try:
                    if is_add:
                        dashboard.add_version(text(params, 'version').strip())
                    elif parts[1] == 'test-apps':
                        dashboard.set_test_apps(names(params))
                    else:
                        error = dashboard.stop_test(parts[2] if len(parts) == 3 else '')
                        if error:
                            raise Stop(error)
                    self.send_json(HTTPStatus.OK, {'ok': True})
                except Stop as error:
                    self.send_json(HTTPStatus.CONFLICT, {'error': str(error)})
                return
            error = dashboard.run(parts[1], parts[2], params)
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
        sys.exit(f'ERROR: port {port} is already used. The dashboard probably runs already: open '
                 'http://odoo.localhost. (Restart it with: systemctl --user restart odoo-dashboard)')
    server = ThreadingHTTPServer(('127.0.0.1', port), make_handler(dashboard, port))
    threading.Thread(target=dashboard.check_new_versions_daily, daemon=True).start()
    print(f'Odoo dashboard: http://odoo.localhost (or http://127.0.0.1:{port})', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
