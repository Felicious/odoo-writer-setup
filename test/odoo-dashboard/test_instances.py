#!/usr/bin/env python3
"""Tests for scripts/odoo-dashboard/instances.py, with a fake Odoo and a fake PostgreSQL.

Run: python3 test/odoo-dashboard/test_instances.py
No network, no PostgreSQL and no Odoo code needed.
"""

import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'scripts' / 'odoo-dashboard'
sys.path.insert(0, str(SCRIPTS))
import instances  # noqa: E402

# PostgreSQL, faked with a JSON file: {"<database>": {"mark": true}}
FAKE_PSQL = r'''#!/usr/bin/env python3
import json, os, re, sys
path = os.environ['FAKE_PG']; dbs = json.load(open(path))
db, sql = sys.argv[sys.argv.index('-d') + 1], sys.argv[-1]
if db != 'postgres' and db not in dbs:
    sys.exit(f'database "{db}" does not exist')
m = re.search(r"datname = '([^']+)'", sql)
if m:
    print('1' if m.group(1) in dbs else '')
elif sql.startswith('select value'):
    if dbs[db].get('odoo') is False:
        sys.exit('relation "ir_config_parameter" does not exist')
    print('1' if dbs[db].get('mark') else '')
elif sql.startswith('insert'):
    dbs[db]['mark'] = True
json.dump(dbs, open(path, 'w'))
'''
FAKE_DROPDB = r'''#!/usr/bin/env python3
import json, os, sys
path = os.environ['FAKE_PG']; dbs = json.load(open(path)); dbs.pop(sys.argv[-1], None)
json.dump(dbs, open(path, 'w'))
'''
# Odoo, faked: records its arguments, creates the database on -i, serves /web/login when started.
FAKE_ODOO = r'''#!/usr/bin/env python3
import http.server, json, os, signal, sys
args = sys.argv[1:]
with open(os.environ['FAKE_CALLS'], 'a') as f:
    f.write(json.dumps(args) + '\n')
if args[:2] == ['server', '--help']:
    print('--without-demo' if os.environ.get('FAKE_OLD_ODOO') else '--with-demo --without-demo')
    sys.exit(0)
if os.environ.get('FAKE_FAIL'):
    if '-i' in args:
        path = os.environ['FAKE_PG']; dbs = json.load(open(path))
        dbs[args[args.index('-d') + 1]] = {}; json.dump(dbs, open(path, 'w'))
    sys.exit(1)
if '--stop-after-init' in args:
    if '-i' in args:
        path = os.environ['FAKE_PG']; dbs = json.load(open(path))
        dbs[args[args.index('-d') + 1]] = {}; json.dump(dbs, open(path, 'w'))
    sys.exit(0)
port = int(next(a for a in args if a.startswith('--http-port=')).split('=')[1])
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')
    def log_message(self, *a): pass
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
http.server.HTTPServer(('127.0.0.1', port), Handler).serve_forever()
'''


def free_ports(count):
    socks = [socket.socket() for _ in range(count)]
    for s in socks:
        s.bind(('127.0.0.1', 0))
    ports = [s.getsockname()[1] for s in socks]
    for s in socks:
        s.close()
    return ports


class InstancesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.work = self.tmp / 'work'
        bin_dir = self.tmp / 'bin'
        bin_dir.mkdir(parents=True)
        for name, code in (('psql', FAKE_PSQL), ('dropdb', FAKE_DROPDB)):
            (bin_dir / name).write_text(code)
            (bin_dir / name).chmod(0o755)
        self.pg = self.tmp / 'pg.json'
        self.pg.write_text('{}')
        self.calls = self.tmp / 'calls.txt'
        self.calls.touch()
        env = {'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'FAKE_PG': str(self.pg), 'FAKE_CALLS': str(self.calls)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ports = free_ports(2)
        config = self.work / 'dashboard' / 'instances.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'dashboard_port': 1, 'versions': [
            {'version': '20.0', 'port': self.ports[0]},
            {'version': 'saas-20.1', 'port': self.ports[1]},
            {'version': 'master', 'port': 2, 'archived': True}]}))
        self.started = []

    def tearDown(self):
        for inst in self.started:
            inst.stop()

    def instance(self, version='20.0'):
        config = instances.load_config(self.work)
        inst = instances.find(self.work, config, version)
        self.started.append(inst)
        return inst

    def fake_code(self, version='20.0'):
        """A version folder that odoo_versions.py accepts as set up, with the fake Odoo in it."""
        root = self.work / 'versions' / version
        (root / 'odoo').mkdir(parents=True)
        (root / 'enterprise').mkdir()
        (root / 'odoo' / 'odoo-bin').write_text(FAKE_ODOO)
        (root / '.venv' / 'bin').mkdir(parents=True)
        (root / '.venv' / 'bin' / 'python').symlink_to(sys.executable)
        state = {'odoo': 'a' * 40, 'enterprise': 'b' * 40, 'requirements': hashlib.sha256(b'').hexdigest()}
        (root / '.start-odoo.json').write_text(json.dumps(state))

    def odoo_calls(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def test_names(self):
        self.assertEqual([instances.address_name(v) for v in ('20.0', '18.0', 'saas-20.1', 'master')],
                         ['odoo20', 'odoo18', 'saas-20-1', 'master'])
        inst = self.instance('saas-20.1')
        self.assertEqual((inst.database, inst.status()['address']), ('dashboard_saas_20_1', 'saas-20-1.localhost'))

    def test_default_config(self):
        work = self.tmp / 'fresh'
        config = instances.load_config(work)
        self.assertEqual([(v['version'], v['port']) for v in config['versions']],
                         [('20.0', 8061), ('master', 8062), ('19.0', 8063), ('18.0', 8064), ('saas-20.1', 8065)])
        self.assertTrue((work / 'dashboard' / 'instances.json').exists())

    def test_install_start_stop(self):
        self.fake_code()
        inst = self.instance()
        self.assertEqual(inst.status()['state'], 'not installed')
        self.assertTrue(inst.install(['sale', 'web_enterprise'], demo=True)['installed'])
        install = self.odoo_calls()[-1]
        self.assertIn('web_enterprise,sale', install)
        self.assertIn('--with-demo', install)
        self.assertIn('--db-filter=^dashboard_odoo20$', install)
        self.assertEqual(inst.status()['state'], 'stopped')
        self.assertFalse(inst.install([], demo=True)['installed'])

        self.assertEqual(inst.start()['state'], 'running')
        self.assertIn('--http-interface=127.0.0.1', self.odoo_calls()[-1])
        self.assertFalse(inst.start()['started'])
        self.assertTrue(inst.stop()['stopped'])
        self.assertEqual(inst.status()['state'], 'stopped')
        self.assertFalse(instances.port_in_use(inst.port))

    def test_demo_options_for_older_versions(self):
        self.fake_code()
        inst = self.instance()
        with mock.patch.dict(os.environ, {'FAKE_OLD_ODOO': '1'}):
            self.assertEqual(inst.demo_args(True), [])
            self.assertEqual(inst.demo_args(False), ['--without-demo=all'])
        self.assertEqual(inst.demo_args(True), ['--with-demo'])
        self.assertEqual(inst.demo_args(False), [])

    def test_failed_install_removes_the_half_made_database(self):
        self.fake_code()
        inst = self.instance()
        with mock.patch.dict(os.environ, {'FAKE_FAIL': '1'}):
            with self.assertRaisesRegex(instances.Stop, 'failed'):
                inst.install([], demo=True)
        self.assertEqual(json.loads(self.pg.read_text()), {})

    def test_databases_it_did_not_make_are_left_alone(self):
        self.fake_code()
        self.pg.write_text(json.dumps({'dashboard_odoo20': {}}))
        with self.assertRaisesRegex(instances.Stop, 'did not create'):
            self.instance().install([], demo=True)
        self.pg.write_text(json.dumps({'dashboard_odoo20': {'odoo': False}}))
        self.assertFalse(self.instance().is_managed())

    def test_port_used_by_another_program(self):
        self.fake_code()
        inst = self.instance()
        inst.install([], demo=True)
        with socket.socket() as other:
            other.bind(('127.0.0.1', inst.port))
            other.listen()
            with self.assertRaisesRegex(instances.Stop, 'already used'):
                inst.start()

    def test_stop_never_kills_another_process(self):
        self.fake_code()
        inst = self.instance()
        other = subprocess.Popen(['sleep', '30'])
        self.addCleanup(other.kill)
        inst.pid_file.parent.mkdir(parents=True)
        inst.pid_file.write_text(str(other.pid))
        self.assertIsNone(inst.pid())
        self.assertFalse(inst.stop()['stopped'])
        self.assertIsNone(other.poll())

    def test_crash_while_starting(self):
        self.fake_code()
        inst = self.instance()
        inst.install([], demo=True)
        with mock.patch.dict(os.environ, {'FAKE_FAIL': '1'}):
            with self.assertRaisesRegex(instances.Stop, 'stopped while starting'):
                inst.start()
        self.assertFalse(inst.pid_file.exists())

    def test_update_restarts_and_updates_the_database(self):
        self.fake_code()
        inst = self.instance()
        inst.install([], demo=True)
        inst.start()
        with mock.patch.object(inst.code, 'update', return_value={'updated': ['odoo']}):
            result = inst.update()
        self.assertEqual((result['updated'], result['state']), (['odoo'], 'running'))
        self.assertTrue(any('-u' in c and 'all' in c for c in self.odoo_calls()))
        calls = len(self.odoo_calls())
        with mock.patch.object(inst.code, 'update', return_value={'updated': []}):
            inst.update()
        self.assertFalse(any('-u' in c for c in self.odoo_calls()[calls:]))

    def test_archived_and_unknown_versions(self):
        with self.assertRaisesRegex(instances.Stop, 'archived'):
            self.instance('master').start()
        self.assertEqual(self.instance('master').status()['state'], 'archived')
        with self.assertRaisesRegex(instances.Stop, 'not on the dashboard'):
            instances.find(self.work, instances.load_config(self.work), '17.0')

    def test_addresses(self):
        config = instances.load_config(self.work)
        text = instances.caddy_sites(config)
        self.assertIn('http://odoo.localhost {\n\tbind 127.0.0.1 [::1]\n\treverse_proxy 127.0.0.1:1\n}', text)
        self.assertIn(f'http://saas-20-1.localhost {{\n\tbind 127.0.0.1 [::1]\n\treverse_proxy 127.0.0.1:{self.ports[1]}', text)
        self.assertNotIn('master', text)

    def test_sync_addresses(self):
        config = instances.load_config(self.work)
        caddy_file = self.tmp / 'odoo-dashboard.caddy'
        reloads = self.tmp / 'reloads.txt'
        fake = self.tmp / 'bin' / 'caddy'
        fake.write_text(f'#!/bin/sh\necho "$@" >> {reloads}\n[ -z "$FAKE_CADDY_FAIL" ] || {{ echo bad >&2; exit 1; }}\n')
        fake.chmod(0o755)
        with mock.patch.object(instances, 'CADDY_FILE', caddy_file):
            self.assertFalse(instances.sync_addresses(config))
            self.assertEqual(self.instance().status()['url'], f'http://127.0.0.1:{self.ports[0]}')
            caddy_file.touch()
            self.assertTrue(instances.sync_addresses(config))
            self.assertEqual(caddy_file.read_text(), instances.caddy_sites(config))
            self.assertTrue(instances.sync_addresses(config))
            self.assertEqual(len(reloads.read_text().splitlines()), 1)
            self.assertIn('reload --config /etc/caddy/Caddyfile', reloads.read_text())
            self.assertEqual(self.instance().status()['url'], 'http://odoo20.localhost')
            config['versions'][2]['archived'] = False
            with mock.patch.dict(os.environ, {'FAKE_CADDY_FAIL': '1'}):
                with self.assertRaisesRegex(instances.Stop, 'Caddy refused'):
                    instances.sync_addresses(config)

    def test_proxy_mode(self):
        self.fake_code()
        inst = self.instance()
        inst.install([], demo=True)
        inst.start()
        self.assertIn('--proxy-mode', self.odoo_calls()[-1])

    def test_command_line(self):
        proc = subprocess.run([sys.executable, str(SCRIPTS / 'instances.py'), '--workspace', str(self.work),
                               'status', '--json'], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([r['state'] for r in json.loads(proc.stdout)], ['not installed', 'not installed', 'archived'])
        proc = subprocess.run([sys.executable, str(SCRIPTS / 'instances.py'), '--workspace', str(self.work),
                               'start', '17.0'], capture_output=True, text=True)
        self.assertIn('not on the dashboard', proc.stderr)


if __name__ == '__main__':
    # start() leaves Odoo running on purpose, so Python warns that its process is still running.
    unittest.main(warnings='ignore')
