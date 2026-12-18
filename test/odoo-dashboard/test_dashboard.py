"""Tests for dashboard.py: the page, the API and its protections. Uses a fake instances.Instance."""

import http.client
import json
import sys
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts' / 'odoo-dashboard'))
import dashboard  # noqa: E402
import instances  # noqa: E402

CONFIG = {'dashboard_port': 8060, 'versions': [
    {'version': '20.0', 'port': 8061}, {'version': 'master', 'port': 8062, 'archived': True},
    {'version': '19.0', 'port': 8063}]}


class FakeInstance:
    running = set()
    gate = threading.Event()
    calls = []
    apps = ['sale']

    def __init__(self, workspace, entry):
        self.version, self.port = entry['version'], entry['port']
        self.archived = entry.get('archived', False)
        self.hidden = entry.get('hidden', False)
        self.workspace = workspace
        self.log_file = Path('/logs') / f'{self.version}.log'

    def pid(self):
        return 1 if self.version in self.running else None

    def is_installed(self):
        return self.version != '19.0'

    def status_url(self):
        return f'http://odoo{self.version}.localhost'

    def open_url(self, user='admin'):
        return self.status_url() + '/dashboard/login?token=secret' + ('' if user == 'admin' else f'&user={user}')

    def login_users(self):
        self.calls.append(('login_users',))
        return ['admin', 'demo']

    def start(self):
        self.gate.wait(5)
        if self.version == '20.0' and 'fail' in self.running:
            raise instances.Stop('Odoo did not start.')
        self.running.add(self.version)

    def stop(self):
        self.running.discard(self.version)

    def list_apps(self):
        return [{'name': 'sale', 'title': 'Sales', 'installed': True}]

    def snapshots(self):
        return [{'id': '20261218-101500', 'label': 'Before the demo'}]

    def install_apps(self, apps):
        self.calls.append(('apps', apps))

    def reset(self, keep_apps, demo=None):
        self.calls.append(('reset', keep_apps, demo))

    def save_snapshot(self, label):
        self.calls.append(('snapshot', label))

    def restore_snapshot(self, snapshot_id):
        if snapshot_id == 'bad':
            raise instances.Stop('19.0 has no snapshot bad.')
        self.calls.append(('restore', snapshot_id))

    def delete_snapshot(self, snapshot_id):
        self.calls.append(('delete', snapshot_id))

    demo = True

    def update(self):
        self.calls.append(('update',))

    def template(self):
        return mock.Mock(is_managed=lambda: self.version == '20.0')

    def install(self, apps, demo):
        self.calls.append(('install', apps, demo))

    def archive(self):
        self.calls.append(('archive',))

    def unarchive(self):
        self.calls.append(('unarchive',))

    def hide(self):
        self.calls.append(('hide',))

    def show(self):
        self.calls.append(('show',))


class DashboardTest(unittest.TestCase):
    def setUp(self):
        FakeInstance.running = set()
        FakeInstance.calls = []
        FakeInstance.gate.set()
        patches = [
            mock.patch.object(instances, 'Instance', FakeInstance),
            mock.patch.object(instances, 'load_config', lambda workspace: json.loads(json.dumps(CONFIG))),
            mock.patch.object(instances, 'sync_addresses', lambda config: False),
            mock.patch.object(instances, 'answers', lambda port: True),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.dash = dashboard.Dashboard(Path('/work'))
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), dashboard.make_handler(self.dash, 8060))
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, headers=None, host='odoo.localhost', body=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        conn.request(method, path, body=body, headers={'Host': host, **(headers or {})})
        response = conn.getresponse()
        body = response.read().decode()
        conn.close()
        return response.status, body

    def post(self, path, params=None):
        body = json.dumps(params) if params is not None else None
        return self.request('POST', path, {'X-Odoo-Dashboard': '1'}, body=body)

    def row(self, version):
        return next(v for v in json.loads(self.request('GET', '/api/status')[1])['versions']
                    if v['version'] == version)

    def states(self):
        status, body = self.request('GET', '/api/status')
        self.assertEqual(status, 200)
        return {v['version']: (v['state'], v['busy']) for v in json.loads(body)['versions']}

    def wait_idle(self, version):
        for _ in range(50):
            if self.states()[version][1] is None:
                return
            time.sleep(0.05)
        self.fail(f'{version} stayed busy')

    def test_page(self):
        status, body = self.request('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn('<title>Odoo dashboard</title>', body)

    def test_status(self):
        self.assertEqual(self.states(), {'20.0': ('stopped', None), 'master': ('archived', None),
                                         '19.0': ('not installed', None)})

    def test_start_and_stop(self):
        FakeInstance.gate.clear()
        self.assertEqual(self.post('/api/start/20.0')[0], 202)
        self.assertEqual(self.states()['20.0'], ('stopped', 'start'))
        status, body = self.post('/api/start/20.0')
        self.assertEqual(status, 409)
        self.assertIn('busy', body)
        FakeInstance.gate.set()
        self.wait_idle('20.0')
        self.assertEqual(self.states()['20.0'], ('running', None))
        self.assertEqual(self.row('20.0')['open_url'], 'http://odoo20.0.localhost/dashboard/login?token=secret')
        self.assertEqual(self.row('20.0')['open_urls'], {
            'admin': 'http://odoo20.0.localhost/dashboard/login?token=secret',
            'demo': 'http://odoo20.0.localhost/dashboard/login?token=secret&user=demo'})
        self.assertEqual(FakeInstance.calls.count(('login_users',)), 1)  # read once per run of Odoo
        self.assertEqual(self.post('/api/stop/20.0')[0], 202)
        self.wait_idle('20.0')
        self.assertEqual(self.states()['20.0'], ('stopped', None))

    def test_failed_action_shows_error(self):
        FakeInstance.running.add('fail')
        self.post('/api/start/20.0')
        self.wait_idle('20.0')
        _, body = self.request('GET', '/api/status')
        row = json.loads(body)['versions'][0]
        self.assertEqual(row['error'], 'Odoo did not start.')
        self.assertEqual(row['log'], '/logs/20.0.log')

    def test_lists(self):
        status, body = self.request('GET', '/api/apps/20.0')
        self.assertEqual((status, json.loads(body)[0]['name']), (200, 'sale'))
        status, body = self.request('GET', '/api/snapshots/20.0')
        self.assertEqual((status, json.loads(body)[0]['label']), (200, 'Before the demo'))
        self.assertEqual(self.request('GET', '/api/apps/9.0')[0], 409)
        self.assertEqual(self.request('GET', '/api/apps/20.0', host='evil.example')[0], 403)

    def test_actions_with_params(self):
        for path, params, call, message in [
                ('/api/apps/20.0', {'apps': ['sale', 'mrp']}, ('apps', ['sale', 'mrp']), 'Apps installed.'),
                ('/api/reset/20.0', {'keep_apps': False}, ('reset', False, None), 'Reset done.'),
                ('/api/reset/20.0', {'demo': False}, ('reset', True, False), 'Reset done.'),
                ('/api/snapshot/20.0', {'label': 'Demo'}, ('snapshot', 'Demo'), 'Snapshot saved.'),
                ('/api/restore/20.0', {'id': '20261218-101500'}, ('restore', '20261218-101500'),
                 'Snapshot restored.'),
                ('/api/delete-snapshot/20.0', {'id': '20261218-101500'}, ('delete', '20261218-101500'),
                 'Snapshot deleted.')]:
            self.assertEqual(self.post(path, params)[0], 202, path)
            self.wait_idle('20.0')
            self.assertEqual(FakeInstance.calls[-1], call)
            self.assertEqual(self.row('20.0')['done'], message)

    def test_bad_params(self):
        self.assertEqual(self.post('/api/apps/20.0', {'apps': 'sale'})[0], 202)
        self.wait_idle('20.0')
        self.assertEqual(self.row('20.0')['error'], 'apps must be a list of app names.')
        self.post('/api/restore/20.0', {'id': 'bad'})
        self.wait_idle('20.0')
        self.assertEqual(self.row('20.0')['error'], '19.0 has no snapshot bad.')
        self.post('/api/reset/20.0', {'demo': 'no'})
        self.wait_idle('20.0')
        self.assertEqual(self.row('20.0')['error'], 'demo must be true or false.')
        status, _ = self.request('POST', '/api/reset/20.0', {'X-Odoo-Dashboard': '1'}, body='not json')
        self.assertEqual(status, 400)
        status, _ = self.request('POST', '/api/reset/20.0', {'X-Odoo-Dashboard': '1'}, body='[1]')
        self.assertEqual(status, 400)
        self.assertEqual(FakeInstance.calls, [])

    def test_install_archive_unarchive(self):
        for action, params, call in (('install', {}, ('install', ['sale'], True)),
                                     ('install', {'demo': False}, ('install', ['sale'], False)),
                                     ('archive', {}, ('archive',)), ('unarchive', {}, ('unarchive',)),
                                     ('hide', {}, ('hide',)), ('show', {}, ('show',))):
            self.assertEqual(self.post(f'/api/{action}/20.0', params)[0], 202)
            self.wait_idle('20.0')
            self.assertEqual(FakeInstance.calls[-1], call)

    def test_move_to_newer(self):
        moved = []
        with mock.patch.object(instances, 'move_to_newer', lambda workspace, version: moved.append(version)):
            self.assertEqual(self.post('/api/move-to-newer/20.0', {})[0], 202)
            self.wait_idle('20.0')
        self.assertEqual(moved, ['20.0'])

    def test_add_version(self):
        added = []

        def add(workspace, version):
            if version == 'saas-9.9':
                raise instances.Stop('odoo and enterprise have no branch named saas-9.9.')
            added.append(version)
        with mock.patch.object(instances, 'add_version', add):
            self.assertEqual(self.post('/api/add-version', {'version': ' saas-19.4 '})[0], 200)
            status, body = self.post('/api/add-version', {'version': 'saas-9.9'})
            self.assertEqual((status, json.loads(body)['error'][:26]), (409, 'odoo and enterprise have n'))
            self.assertEqual(self.request('POST', '/api/add-version', body='{"version": "x"}')[0], 403)
        self.assertEqual(added, ['saas-19.4'])
        self.assertEqual(self.dash.done['saas-19.4'], 'Added. Install it to use it.')

    def test_check_new_versions(self):
        with mock.patch.object(instances, 'check_new_versions', lambda workspace: ['saas-20.2']):
            self.dash.check_new_versions()
        self.assertIn('automatically', self.dash.done['saas-20.2'])
        with mock.patch.object(instances, 'check_new_versions', side_effect=instances.Stop('offline')):
            self.dash.check_new_versions()  # logged, not raised

    def test_update(self):
        self.assertEqual(self.post('/api/update/20.0')[0], 202)
        self.wait_idle('20.0')
        self.assertEqual((FakeInstance.calls[-1], self.row('20.0')['done']), (('update',), 'Updated to the latest code.'))

    def test_quick_tests(self):
        status = json.loads(self.request('GET', '/api/status')[1])
        self.assertEqual((status['tests'], status['test_apps']), ([], None))
        self.assertEqual(json.loads(self.request('GET', '/api/app-choices')[1])[0]['name'], 'sale')
        saved, built = [], []
        with mock.patch.object(instances, 'set_test_apps', lambda workspace, apps: saved.append(apps) or apps), \
                mock.patch.object(instances, 'build_template', lambda inst, apps: built.append(inst.version)):
            self.assertEqual(self.post('/api/test-apps', {'apps': ['sale', 'mrp']})[0], 200)
            for _ in range(50):
                if built:
                    break
                time.sleep(0.05)
        self.assertEqual((saved, built), ([['sale', 'mrp']], ['20.0']))  # only the versions that have a template
        stopped = []
        with mock.patch.object(instances, 'stop_test', lambda workspace, test_id: stopped.append(test_id)):
            self.assertEqual(self.post('/api/test-stop/odoo20-test1', {})[0], 200)
            for _ in range(50):
                if stopped:
                    break
                time.sleep(0.05)
        self.assertEqual(stopped, ['odoo20-test1'])
        self.assertEqual(self.request('POST', '/api/test-stop/odoo20-test1', body='{}')[0], 403)

    def test_unknown_version_and_action(self):
        self.assertEqual(self.post('/api/start/9.0')[0], 409)
        self.assertEqual(self.post('/api/delete/20.0')[0], 404)
        self.assertEqual(self.post('/api/start')[0], 404)

    def test_protections(self):
        self.assertEqual(self.request('POST', '/api/stop/20.0')[0], 403)
        self.assertEqual(self.request('GET', '/api/status', host='evil.example')[0], 403)
        self.assertEqual(self.request('GET', '/', host='evil.example:8060')[0], 403)
        self.assertEqual(self.request('GET', '/api/status', host='127.0.0.1:8060')[0], 200)
        status, _ = self.request('OPTIONS', '/api/stop/20.0', {'Origin': 'http://evil.example'})
        self.assertEqual(status, 403)
        self.assertEqual(self.states()['20.0'], ('stopped', None))


if __name__ == '__main__':
    unittest.main(warnings='ignore')
