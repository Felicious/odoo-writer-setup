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
elif sql.startswith('insert') and 'odoo_dashboard.managed' in sql:
    dbs[db]['mark'] = True
elif sql.startswith('insert') and 'odoo_dashboard.login_token' in sql:
    dbs[db]['token'] = re.findall(r"'([^']+)'", sql)[1]
elif 'from ir_model_data d join res_users' in sql:
    print('\n'.join(dbs[db].get('users', ['user_admin', 'user_demo', 'demo_user0'])))
elif 'where application' in sql:
    for name in ('mrp', 'sale'):
        state = 'installed' if name in dbs[db].get('modules', []) else 'uninstalled'
        print(f'{name}\x1f{name.title()}\x1f{state}')
elif 'where name in' in sql:
    print('\n'.join(n for n in re.findall(r"'([^']+)'", sql) if n in ('sale', 'mrp', 'web_enterprise')))
json.dump(dbs, open(path, 'w'))
'''
# pg_dump, createdb and pg_restore, faked on the same JSON file: a dump is the database's JSON.
FAKE_PG_DUMP = r'''#!/usr/bin/env python3
import json, os, sys
dbs = json.load(open(os.environ['FAKE_PG']))
json.dump(dbs[sys.argv[-1]], open(sys.argv[sys.argv.index('-f') + 1], 'w'))
'''
FAKE_CREATEDB = r'''#!/usr/bin/env python3
import copy, json, os, sys
path = os.environ['FAKE_PG']; dbs = json.load(open(path))
if '-T' in sys.argv:
    dbs[sys.argv[-1]] = copy.deepcopy(dbs[sys.argv[sys.argv.index('-T') + 1]])
else:
    dbs[sys.argv[-1]] = {}
json.dump(dbs, open(path, 'w'))
'''
FAKE_PG_RESTORE = r'''#!/usr/bin/env python3
import json, os, sys
path = os.environ['FAKE_PG']; dbs = json.load(open(path))
dbs[sys.argv[sys.argv.index('-d') + 1]] = json.load(open(sys.argv[-1]))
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
        db = dbs.setdefault(args[args.index('-d') + 1], {})
        db['modules'] = db.get('modules', []) + args[args.index('-i') + 1].split(',')
        json.dump(dbs, open(path, 'w'))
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
        for name, code in (('psql', FAKE_PSQL), ('dropdb', FAKE_DROPDB), ('pg_dump', FAKE_PG_DUMP),
                           ('createdb', FAKE_CREATEDB), ('pg_restore', FAKE_PG_RESTORE)):
            (bin_dir / name).write_text(code)
            (bin_dir / name).chmod(0o755)
        self.pg = self.tmp / 'pg.json'
        self.pg.write_text('{}')
        self.calls = self.tmp / 'calls.txt'
        self.calls.touch()
        env = {'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'FAKE_PG': str(self.pg), 'FAKE_CALLS': str(self.calls),
               'ODOO_DASHBOARD_STATE': str(self.tmp / 'work' / '.odoo-dashboard')}  # also for the processes it starts
        for patcher in (mock.patch.dict(os.environ, env),
                        mock.patch.object(instances, 'FILESTORE', self.tmp / 'filestore'),
                        mock.patch.object(instances, 'STATE_DIR', self.tmp / 'work' / '.odoo-dashboard')):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ports = free_ports(2)
        config = self.work / '.odoo-dashboard' / 'instances.json'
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

    def db(self, name='dashboard_odoo20'):
        return json.loads(self.pg.read_text()).get(name)

    def edit_db(self, **changes):
        dbs = json.loads(self.pg.read_text())
        dbs['dashboard_odoo20'].update(changes)
        self.pg.write_text(json.dumps(dbs))

    def installed(self, apps=()):
        self.fake_code()
        inst = self.instance()
        inst.install(list(apps), demo=True)
        return inst

    def test_apps(self):
        inst = self.installed()
        self.assertEqual(inst.list_apps(), [{'name': 'mrp', 'title': 'Mrp', 'installed': False},
                                            {'name': 'sale', 'title': 'Sale', 'installed': False}])
        with self.assertRaisesRegex(instances.Stop, 'Not an app name'):
            inst.install_apps(['sale;rm'])
        with self.assertRaisesRegex(instances.Stop, 'no app named nope'):
            inst.install_apps(['nope'])
        inst.install_apps(['sale', 'sale'])
        self.assertIn(['-i', 'sale'], [c[c.index('-i'):c.index('-i') + 2] for c in self.odoo_calls() if '-i' in c])
        self.assertTrue(inst.list_apps()[1]['installed'])
        self.assertEqual(self.instance().apps, ['sale'])  # saved in instances.json
        inst.install_apps(['mrp'])
        self.assertEqual(self.instance().apps, ['sale', 'mrp'])

    def test_shown_apps(self):
        apps = [{'name': name, 'title': title, 'installed': False} for name, title in [
            ('sale_amazon', 'Amazon Connector'), ('hr_appraisal', 'Appraisals'), ('approvals', 'Approvals'),
            ('delivery_dhl_rest', 'DHL Express Shipping'), ('hr_referral', 'Employee Referral'),
            ('iot', 'Internet of Things'), ('obox', 'Obox - Odoo IoT management'),
            ('point_of_sale', 'Point of Sale'), ('mrp_plm', 'Product Lifecycle Management (PLM)'),
            ('pos_restaurant', 'Restaurant'), ('hr_skills', 'Skills Management'),
            ('sale_tiktok', 'TikTok Shop Connector'), ('website_sale', 'eCommerce')]]
        self.assertEqual([app['title'] for app in instances.shown_apps(apps)],
                         ['Appraisals', 'Appraisals - Skills', 'Approvals', 'eCommerce', 'IoT', 'Point of Sale',
                          'Point of Sale - Restaurant', 'Product Lifecycle Management (PLM)', 'Referral'])
        apps[0]['installed'] = True  # an installed connector still shows
        self.assertIn('Amazon Connector', [app['title'] for app in instances.shown_apps(apps)])

    def test_apps_restart_a_running_version(self):
        inst = self.installed()
        inst.start()
        pid = inst.pid()
        result = inst.install_apps(['sale'])
        self.assertTrue(result['started'])
        self.assertNotEqual(inst.pid(), pid)
        self.assertIsNotNone(inst.pid())

    def test_reset(self):
        inst = self.installed(['sale'])
        self.edit_db(edited=True)
        (self.tmp / 'filestore' / 'dashboard_odoo20').mkdir(parents=True)
        (self.tmp / 'filestore' / 'dashboard_odoo20' / 'image').write_text('x')
        result = inst.reset()
        self.assertTrue(result['reset'])
        self.assertNotIn('edited', self.db())
        self.assertIn('sale', self.db()['modules'])
        self.assertFalse((self.tmp / 'filestore' / 'dashboard_odoo20').exists())
        backups = inst.snapshots()
        self.assertEqual([(s['label'], s['automatic']) for s in backups], [('Automatic, before reset', True)])
        inst.reset(keep_apps=False)
        self.assertNotIn('sale', self.db()['modules'])
        self.assertEqual(self.instance().apps, [])
        self.assertEqual(len(inst.snapshots()), 1)  # only the latest automatic snapshot is kept

    def test_reset_refuses_other_databases(self):
        inst = self.installed()
        self.edit_db(mark=False)
        with self.assertRaisesRegex(instances.Stop, 'not installed'):
            inst.reset()
        self.assertIsNotNone(self.db())

    def test_snapshot_and_restore(self):
        inst = self.installed(['sale'])
        self.edit_db(edited='before')
        (self.tmp / 'filestore' / 'dashboard_odoo20').mkdir(parents=True)
        (self.tmp / 'filestore' / 'dashboard_odoo20' / 'image').write_text('saved')
        info = inst.save_snapshot('  Before   the video ')
        self.assertEqual((info['label'], info['automatic'], info['apps']), ('Before the video', False, ['sale']))
        self.assertTrue((inst.snapshot_dir / info['id'] / 'filestore.tar').exists())

        self.edit_db(edited='after')
        (self.tmp / 'filestore' / 'dashboard_odoo20' / 'image').write_text('changed')
        inst.install_apps(['mrp'])
        inst.start()
        calls = len(self.odoo_calls())
        result = inst.restore_snapshot(info['id'])
        self.assertEqual((result['restored'], result['updated'], result['state']), (info['id'], False, 'running'))
        self.assertEqual(self.db()['edited'], 'before')
        self.assertEqual((self.tmp / 'filestore' / 'dashboard_odoo20' / 'image').read_text(), 'saved')
        self.assertEqual(self.instance().apps, ['sale'])
        self.assertFalse(any('-u' in c for c in self.odoo_calls()[calls:]))
        labels = [s['label'] for s in inst.snapshots()]
        self.assertEqual(sorted(labels), ['Automatic, before restore', 'Before the video'])

        # The automatic snapshot holds the database from before the restore.
        backup = next(s for s in inst.snapshots() if s['automatic'])
        inst.restore_snapshot(backup['id'])
        self.assertEqual(self.db()['edited'], 'after')
        self.assertIn(backup['id'], [s['id'] for s in inst.snapshots()])  # not deleted while restored

    def test_restore_from_older_code_updates(self):
        inst = self.installed()
        info = inst.save_snapshot('old')
        info_file = inst.snapshot_dir / info['id'] / 'info.json'
        info_file.write_text(json.dumps({**info, 'code': {'odoo': '0' * 40, 'enterprise': 'b' * 40}}))
        self.assertTrue(inst.restore_snapshot(info['id'])['updated'])
        self.assertIn(['-u', 'all'], [c[c.index('-u'):c.index('-u') + 2] for c in self.odoo_calls() if '-u' in c])

    def test_snapshot_ids(self):
        inst = self.installed()
        first, second = inst.save_snapshot('a'), inst.save_snapshot('b')
        self.assertNotEqual(first['id'], second['id'])
        for bad in ('../../etc', '20990101-000000', ''):
            with self.assertRaisesRegex(instances.Stop, 'no snapshot'):
                inst.restore_snapshot(bad)
        inst.delete_snapshot(first['id'])
        self.assertEqual([s['label'] for s in inst.snapshots()], ['b'])
        self.assertEqual(inst.save_snapshot('')['label'][:12], 'Snapshot of ')

    def branches(self, *names):
        return mock.patch.object(instances, 'remote_branches', lambda workspace, pattern: set(names))

    def test_add_version(self):
        top = max(self.ports) + 1
        with self.branches('saas-19.4', 'saas-20.1'):
            self.assertEqual(instances.add_version(self.work, 'saas-19.4'), {'version': 'saas-19.4', 'port': top})
            for version, error in (('saas-19.4', 'already on the dashboard.'),
                                   ('master', r'already on the dashboard \(archived'),
                                   ('saas-19.3', 'no branch named saas-19.3'),
                                   ('19.0; rm', 'is not a version')):
                with self.assertRaisesRegex(instances.Stop, error):
                    instances.add_version(self.work, version)
        self.assertEqual(self.instance('saas-19.4').status()['state'], 'not installed')

    def test_check_new_versions(self):
        top = max(self.ports) + 1
        with self.branches('saas-19.4', 'saas-20.1', 'saas-20.3', 'saas-20.2', 'saas-x'):
            self.assertEqual(instances.check_new_versions(self.work), ['saas-20.2', 'saas-20.3'])
            self.assertEqual(instances.check_new_versions(self.work), [])
        ports = {v['version']: v['port'] for v in instances.load_config(self.work)['versions']}
        self.assertEqual((ports['saas-20.2'], ports['saas-20.3']), (top, top + 1))

    def test_check_new_versions_without_saas(self):
        instances.change_config(self.work, lambda config: config['versions'].pop(1))
        with self.branches('saas-19.4', 'saas-20.1'):
            self.assertEqual(instances.check_new_versions(self.work), ['saas-20.1'])

    def test_archive(self):
        inst = self.installed(['sale'])
        inst.start()
        with mock.patch.object(instances.Version, 'check_untouched'), \
                mock.patch.object(instances.Version, 'remove') as remove:
            result = inst.archive()
        remove.assert_called_once_with(confirmed=True)
        self.assertEqual(result['state'], 'archived')
        self.assertIsNone(inst.pid())
        self.assertIsNone(self.db())
        snapshot = inst.snapshots()[0]
        self.assertEqual((snapshot['id'], snapshot['automatic']), (result['snapshot'], False))
        self.assertTrue(snapshot['label'].startswith('Before archiving, '))
        self.assertTrue(self.instance().archived)
        self.assertEqual(snapshot['id'], self.instance().entry['archive_snapshot'])
        self.assertTrue((self.work / 'snapshots' / 'odoo20' / snapshot['id'] / 'info.json').exists())
        for action in (inst.start, inst.reset, lambda: inst.install([], True)):
            with self.assertRaisesRegex(instances.Stop, 'archived'):
                action()
        # Unarchive: the code comes back (newer), and the database from the snapshot, updated.
        state = inst.code.root / '.start-odoo.json'
        state.write_text(json.dumps({**json.loads(state.read_text()), 'odoo': 'c' * 40}))
        calls = len(self.odoo_calls())
        with mock.patch.object(instances.Version, 'setup') as setup, mock.patch.object(instances.Version, 'update'):
            result = self.instance().unarchive()
        setup.assert_called_once()
        self.assertEqual((result['state'], result['restored']), ('stopped', snapshot['id']))
        self.assertIn('sale', self.db()['modules'])
        self.assertTrue(any('-u' in c for c in self.odoo_calls()[calls:]))
        inst = self.instance()
        self.assertEqual((inst.apps, inst.entry['db_code']['odoo'], inst.entry['archive_snapshot']), (['sale'], 'c' * 40, None))
        self.assertEqual(len(inst.snapshots()), 1)  # the snapshot is kept

    def test_unarchive_without_snapshot(self):
        self.fake_code()
        inst = self.instance()
        with mock.patch.object(instances.Version, 'check_untouched'), mock.patch.object(instances.Version, 'remove'):
            self.assertIsNone(inst.archive()['snapshot'])
        with mock.patch.object(instances.Version, 'setup') as setup:
            self.assertEqual(self.instance().unarchive()['state'], 'not installed')
        setup.assert_not_called()

    def test_hide_and_show(self):
        inst = self.installed()
        inst.start()
        self.assertEqual(inst.hide()['state'], 'hidden')
        self.assertIsNone(inst.pid())
        self.assertIsNotNone(self.db())  # the database and the code stay
        self.assertNotIn('odoo20', instances.caddy_sites(instances.load_config(self.work)))
        with self.assertRaisesRegex(instances.Stop, 'hidden'):
            self.instance().start()
        with self.assertRaisesRegex(instances.Stop, 'hidden'):
            instances.start_test(self.work, '20.0')
        self.assertEqual(self.instance().show()['state'], 'stopped')
        self.assertIn('odoo20', instances.caddy_sites(instances.load_config(self.work)))

    def test_move_to_newer(self):
        instances.change_config(self.work, lambda config: config['versions'].append({'version': 'saas-19.4', 'port': 3}))
        config = instances.load_config(self.work)
        self.assertEqual(instances.newer_saas(config, 'saas-19.4'), 'saas-20.1')
        self.assertIsNone(instances.newer_saas(config, 'saas-20.1'))
        self.assertIsNone(instances.newer_saas(config, '20.0'))
        self.fake_code('saas-19.4')
        self.fake_code('saas-20.1')
        old = self.instance('saas-19.4')
        old.install(['sale'], demo=False)
        old.port = free_ports(1)[0]
        instances.update_entry(self.work, 'saas-19.4', {'port': old.port})
        old.start()
        self.started.append(self.instance('saas-20.1'))
        result = instances.move_to_newer(self.work, 'saas-19.4')
        self.assertEqual((result['to'], result['status']['state']), ('saas-20.1', 'running'))
        new = self.instance('saas-20.1')
        self.assertEqual((new.apps, new.demo), (['sale'], False))
        self.assertIn('sale', self.db('dashboard_saas_20_1')['modules'])
        self.assertEqual(self.instance('saas-19.4').status()['state'], 'hidden')
        self.assertIsNotNone(self.db('dashboard_saas_19_4'))  # kept
        with self.assertRaisesRegex(instances.Stop, 'No saas version newer'):
            instances.move_to_newer(self.work, 'saas-20.1')

    def test_reset_without_demo(self):
        inst = self.installed()
        calls = len(self.odoo_calls())
        inst.reset(demo=False)
        self.assertFalse(any('--with-demo' in c for c in self.odoo_calls()[calls:]))
        inst = self.instance()
        self.assertFalse(inst.demo)
        calls = len(self.odoo_calls())
        inst.reset()  # keeps the version's setting
        self.assertFalse(any('--with-demo' in c for c in self.odoo_calls()[calls:]))
        inst.reset(demo=True)
        self.assertTrue(self.instance().demo)

    def test_unstable(self):
        self.assertTrue(self.instance('master').status()['unstable'])
        self.assertFalse(self.instance().status()['unstable'])

    def test_archive_keeps_everything_if_the_code_was_changed(self):
        inst = self.installed()
        with mock.patch.object(instances.Version, 'check_untouched', side_effect=instances.Stop('changed files')), \
                mock.patch.object(instances.Version, 'remove') as remove:
            with self.assertRaisesRegex(instances.Stop, 'changed files'):
                inst.archive()
        remove.assert_not_called()
        self.assertIsNotNone(self.db())
        self.assertEqual(inst.snapshots(), [])
        self.assertFalse(self.instance().archived)

    def test_reserved_ports(self):
        instances.change_config(self.work, lambda config: config.update(
            versions=[{'version': '20.0', 'port': 8061}, {'version': '17.0', 'port': 8068}]))
        with self.branches('saas-19.4'):
            self.assertEqual(instances.add_version(self.work, 'saas-19.4')['port'], 8080)

    def test_quick_test(self):
        inst = self.installed(['sale'])
        with self.assertRaisesRegex(instances.Stop, 'Quick tests need the apps'):
            instances.start_test(self.work, '20.0')
        with self.assertRaisesRegex(instances.Stop, 'at most 5'):
            instances.set_test_apps(self.work, ['a', 'b', 'c', 'd', 'e', 'f'])
        self.assertEqual(instances.set_test_apps(self.work, ['mrp', ' sale', 'mrp', 'nope']), ['mrp', 'sale', 'nope'])
        self.edit_db(edited='mine')
        with mock.patch.object(instances, 'TEST_PORTS', range(self.ports[1] + 1, self.ports[1] + 50)):
            first = instances.start_test(self.work, '20.0')
            self.assertTrue(first['template_built'])
            self.assertEqual(first['missing_apps'], ['nope'])
            template = self.db('dashboard_odoo20_template')
            self.assertEqual(sorted(template['modules']), ['mrp', 'sale', 'web_enterprise'])
            test_db = self.db('dashboard_odoo20_test1')
            self.assertEqual(test_db['modules'], template['modules'])
            self.assertNotIn('edited', test_db)  # a copy of the template, not of the writer's database
            self.assertEqual(first['id'], 'odoo20-test1')
            self.assertIn('/dashboard/login?token=', first['open_url'])
            self.assertTrue(instances.answers(first['port']))

            second = instances.start_test(self.work, '20.0', apps=['mrp'])
            self.assertFalse(second['template_built'])  # the template is reused
            self.assertEqual((second['id'], second['port']), ('odoo20-test2', first['port'] + 1))
            self.assertEqual(self.instance().apps, ['sale'])  # the version's settings are unchanged
            self.assertEqual([t['id'] for t in instances.list_tests(self.work)], ['odoo20-test1', 'odoo20-test2'])
            self.assertIn('odoo20-test1', instances.caddy_sites(instances.load_config(self.work)))

            for test in (first, second):
                instances.stop_test(self.work, test['id'])
                self.assertIsNone(self.db(f'dashboard_odoo20_test{test["id"][-1]}'))
                self.assertFalse(instances.port_in_use(test['port']))
            self.assertEqual(instances.list_tests(self.work), [])
            self.assertIsNotNone(self.db('dashboard_odoo20_template'))
            self.assertEqual(self.db()['edited'], 'mine')
            for bad in ('odoo20-test9', '../x', 'odoo20'):
                with self.assertRaises(instances.Stop):
                    instances.stop_test(self.work, bad)

    def test_template_rebuilt_when_apps_or_code_change(self):
        inst = self.installed()
        instances.set_test_apps(self.work, ['sale'])
        self.assertTrue(instances.template_is_stale(inst, ['sale']))
        instances.build_template(inst, ['sale'])
        inst = self.instance()
        self.assertFalse(instances.template_is_stale(inst, ['sale']))
        self.assertTrue(instances.template_is_stale(inst, ['sale', 'mrp']))
        state = inst.code.root / '.start-odoo.json'
        state.write_text(json.dumps({**json.loads(state.read_text()), 'odoo': 'c' * 40}))
        self.assertTrue(instances.template_is_stale(inst, ['sale']))

    def test_start_catches_up_with_code_changed_elsewhere(self):
        inst = self.installed()
        self.assertEqual(self.instance().entry['db_code'], inst.code_commits())
        state = inst.code.root / '.start-odoo.json'
        state.write_text(json.dumps({**json.loads(state.read_text()), 'odoo': 'c' * 40}))  # /start-odoo updated it
        inst = self.instance()
        inst.start()
        self.assertIn(['-u', 'all'], [c[c.index('-u'):c.index('-u') + 2] for c in self.odoo_calls() if '-u' in c])
        self.assertEqual(self.instance().entry['db_code']['odoo'], 'c' * 40)
        self.assertEqual([s['label'] for s in inst.snapshots()], ['Automatic, before update'])
        inst.stop()
        calls = len(self.odoo_calls())
        inst.start()
        self.assertFalse(any('-u' in c for c in self.odoo_calls()[calls:]))  # only once

    def test_archive_removes_template_and_tests(self):
        self.installed()
        instances.set_test_apps(self.work, [])
        with mock.patch.object(instances, 'TEST_PORTS', range(self.ports[1] + 1, self.ports[1] + 50)):
            test = instances.start_test(self.work, '20.0')
        with mock.patch.object(instances.Version, 'check_untouched'), mock.patch.object(instances.Version, 'remove'):
            self.instance().archive()
        self.assertIsNone(self.db('dashboard_odoo20_template'))
        self.assertIsNone(self.db('dashboard_odoo20_test1'))
        self.assertFalse(instances.answers(test['port']))
        self.assertEqual(instances.list_tests(self.work), [])

    def test_state_in_the_setup_folder(self):
        self.assertEqual(instances.STATE_DIR.name, '.odoo-dashboard')
        script = ROOT / 'scripts' / 'odoo-dashboard' / 'instances.py'
        proc = subprocess.run([sys.executable, '-I', '-c', 'import sys; sys.path.insert(0, sys.argv[1]); '
                               'import instances; print(instances.STATE_DIR)', str(script.parent)],
                              capture_output=True, text=True, env={k: v for k, v in os.environ.items()
                                                                   if k != 'ODOO_DASHBOARD_STATE'})
        self.assertEqual(proc.stdout.strip(), str(ROOT / '.odoo-dashboard'))
        self.assertIn('.odoo-dashboard/', (ROOT / '.gitignore').read_text().splitlines())  # git ignores it

    def test_names(self):
        self.assertEqual([instances.address_name(v) for v in ('20.0', '18.0', 'saas-20.1', 'master')],
                         ['odoo20', 'odoo18', 'saas-20-1', 'master'])
        inst = self.instance('saas-20.1')
        self.assertEqual((inst.database, inst.status()['address']), ('dashboard_saas_20_1', 'saas-20-1.localhost'))

    def test_default_config(self):
        work = self.tmp / 'fresh'
        with mock.patch.object(instances, 'STATE_DIR', work / '.odoo-dashboard'):
            config = instances.load_config(work)
        self.assertEqual([(v['version'], v['port']) for v in config['versions']],
                         [('20.0', 8061), ('master', 8062), ('19.0', 8063), ('18.0', 8064), ('saas-20.1', 8065)])
        self.assertTrue((work / '.odoo-dashboard' / 'instances.json').exists())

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

    def test_login_token(self):
        inst = self.installed()
        self.assertEqual(inst.open_url(), inst.status_url())
        inst.start()
        token = self.db()['token']
        self.assertGreaterEqual(len(token), 40)
        self.assertEqual(inst.token_file.read_text().strip(), token)
        self.assertEqual(oct(inst.token_file.stat().st_mode & 0o777), '0o600')
        self.assertTrue(inst.open_url().endswith(f'/dashboard/login?token={token}'))
        args = self.odoo_calls()[-1]
        self.assertIn('--load=base,web,dashboard_autologin', args)
        self.assertTrue(any(a.startswith('--addons-path=') and a.endswith('/addons') for a in args))
        inst.stop()
        self.assertFalse(inst.token_file.exists())
        (inst.code.root / 'odoo' / 'addons' / 'rpc').mkdir(parents=True)
        inst.start()
        self.assertNotEqual(self.db()['token'], token)
        self.assertIn('--load=base,rpc,web,dashboard_autologin', self.odoo_calls()[-1])

    def test_open_as_users(self):
        inst = self.installed()
        self.assertEqual(inst.login_users(), ['admin', 'demo', 'portal'])
        self.edit_db(users=['user_admin', 'user_light'])
        self.assertEqual(inst.login_users(), ['admin', 'light'])
        inst.start()
        token = self.db()['token']
        self.assertTrue(inst.open_url().endswith(f'?token={token}'))
        self.assertTrue(inst.open_url('light').endswith(f'?token={token}&user=light'))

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
