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

    def __init__(self, workspace, entry):
        self.version, self.port = entry['version'], entry['port']
        self.archived = entry.get('archived', False)
        self.log_file = Path('/logs') / f'{self.version}.log'

    def pid(self):
        return 1 if self.version in self.running else None

    def is_installed(self):
        return self.version != '19.0'

    def status_url(self):
        return f'http://odoo{self.version}.localhost'

    def start(self):
        self.gate.wait(5)
        if self.version == '20.0' and 'fail' in self.running:
            raise instances.Stop('Odoo did not start.')
        self.running.add(self.version)

    def stop(self):
        self.running.discard(self.version)


class DashboardTest(unittest.TestCase):
    def setUp(self):
        FakeInstance.running = set()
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

    def request(self, method, path, headers=None, host='odoo.localhost'):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        conn.request(method, path, headers={'Host': host, **(headers or {})})
        response = conn.getresponse()
        body = response.read().decode()
        conn.close()
        return response.status, body

    def post(self, path):
        return self.request('POST', path, {'X-Odoo-Dashboard': '1'})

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
