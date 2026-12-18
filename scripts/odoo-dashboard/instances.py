#!/usr/bin/env python3
"""Install, start, stop and update the dashboard's Odoo versions, each on its own fixed port.

    instances.py status [--json]                     every version, its port and whether it runs
    instances.py install <version> [--apps a,b] [--no-demo]
                                                     download the code and create the database
    instances.py start <version>                     start it in the background
    instances.py stop <version>                      stop it
    instances.py update <version>                    get the latest code and update the database
    instances.py apps <version> [--install a,b]      list the apps, or install some
    instances.py reset <version> [--no-apps]         delete the database and create it again
    instances.py snapshots <version>                 list the saved snapshots
    instances.py snapshot <version> [--label text]   save the database and its files
    instances.py restore <version> <id>              go back to a snapshot
    instances.py delete-snapshot <version> <id>      delete a snapshot
    instances.py add <version>                       add a version, such as saas-19.4, at the next port
    instances.py archive <version>                   hide it and delete its code and database
    instances.py unarchive <version>                 show it again (then install it)
    instances.py check-new                           add saas versions newer than those on the list

The list of versions is in ~/Documents/odoo/dashboard/instances.json. It is created with the
team's defaults the first time. Each version runs from its own code copy in
~/Documents/odoo/versions/<version>/ (see odoo_versions.py), never from the main odoo and
enterprise folders, and uses its own database, named dashboard_<name>.

Each version also gets an address with no port, such as http://odoo20.localhost: Caddy (installed
by setup.sh) forwards it to the version's port. This script writes Caddy's list of addresses,
/etc/caddy/odoo-dashboard.caddy, whenever it runs. Without Caddy, use http://127.0.0.1:<port>.

Reset and Restore first save an automatic snapshot of the current database (only the latest one
is kept), so a click by mistake can be undone with Restore.

Each version's settings are kept in instances.json: "apps" (the apps installed with this script,
which Reset installs again) and "demo" (false if it was installed without demo data).

Archive saves the database as a snapshot named "Before archiving", then deletes the version's code
copy and database (about 2 GB). Its snapshots are kept: after Unarchive and Install, restore it.

New saas versions: check-new adds every saas branch of odoo and enterprise that is newer than the
newest saas version on the list. The dashboard runs it once a day.

Open, without the login page: start loads the add-on in addons/dashboard_autologin (as a
server-wide module, so no database contains it) and writes a new random token in the database and
in dashboard/run/<name>.token. http://<address>/dashboard/login?token=<token> logs the browser in
as admin. Without the right token, it shows the usual login page.

This script only touches what it made: version folders made by odoo_versions.py, databases
marked as dashboard databases, and Odoo processes it started (it checks their command line).
"""

import argparse
import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from odoo_versions import REPOS, STATE, VERSION_RE, Stop, Version, git, log  # noqa: E402

DASHBOARD_PORT = 8060
DEFAULT_VERSIONS = [
    {'version': '20.0', 'port': 8061},
    {'version': 'master', 'port': 8062, 'archived': True},
    {'version': '19.0', 'port': 8063},
    {'version': '18.0', 'port': 8064},
    {'version': 'saas-20.1', 'port': 8065},
]
BASE_APPS = ['web_enterprise']
MARK = 'odoo_dashboard.managed'
TOKEN_KEY = 'odoo_dashboard.login_token'
ADDONS = Path(__file__).resolve().parent / 'addons'
# The users Open can log in as (see addons/dashboard_autologin): name -> XML id in module base.
LOGIN_USERS = {'admin': 'user_admin', 'demo': 'user_demo', 'light': 'user_light', 'portal': 'demo_user0'}
START_TIMEOUT = 300
STOP_TIMEOUT = 60
ODOO_TIMEOUT = 3600
FILESTORE = Path.home() / '.local' / 'share' / 'Odoo' / 'filestore'
SNAPSHOT_ID = re.compile(r'^\d{8}-\d{6}(-\d+)?$')
MODULE_NAME = re.compile(r'^[a-z0-9_]+$')
AUTOMATIC = 'Automatic, before '
CADDY_MAIN = Path('/etc/caddy/Caddyfile')
CADDY_FILE = Path(os.environ.get('ODOO_DASHBOARD_CADDY_FILE', '/etc/caddy/odoo-dashboard.caddy'))


def address_name(version):
    """20.0 -> odoo20, saas-20.1 -> saas-20-1, master -> master."""
    if version.endswith('.0') and version[:-2].isdigit():
        return 'odoo' + version[:-2]
    return version.replace('.', '-')


def psql(db, sql):
    proc = subprocess.run(['psql', '-X', '-d', db, '-F', '\x1f', '-tAc', sql], capture_output=True, text=True)
    if proc.returncode:
        raise Stop(f'PostgreSQL refused a query on {db}: {proc.stderr.strip()}')
    return proc.stdout.strip()


def alive(pid):
    """True if the process runs. A finished child of this process (a zombie) is collected and counts
    as stopped: the dashboard is a long-running parent of the Odoo processes it starts."""
    try:
        state = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    if state == 'Z':
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
        return False
    return True


def port_in_use(port):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(('127.0.0.1', port)) == 0


def answers(port):
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/web/login', timeout=5) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError):
        return False


class Instance:
    def __init__(self, workspace, entry):
        self.workspace = workspace
        self.entry = entry
        self.version = entry['version']
        self.port = entry['port']
        self.archived = entry.get('archived', False)
        self.name = address_name(self.version)
        self.database = 'dashboard_' + self.name.replace('-', '_')
        self.code = Version(workspace, self.version)
        state = workspace / 'dashboard'
        self.log_file = state / 'logs' / f'{self.name}.log'
        self.pid_file = state / 'run' / f'{self.name}.pid'
        self.token_file = state / 'run' / f'{self.name}.token'
        self.snapshot_dir = state / 'snapshots' / self.name
        self.filestore = FILESTORE / self.database

    @property
    def apps(self):
        return self.entry.get('apps', [])

    @property
    def demo(self):
        return self.entry.get('demo', True)

    def code_commits(self):
        state = self.code.state()
        return {'odoo': state.get('odoo'), 'enterprise': state.get('enterprise')}

    def save_settings(self, **changes):
        self.entry.update(changes)
        update_entry(self.workspace, self.version, changes)

    # --- what exists ---

    def database_exists(self):
        return psql('postgres', f"select 1 from pg_database where datname = '{self.database}'") == '1'

    def is_managed(self):
        if not self.database_exists():
            return False
        try:
            return psql(self.database, f"select value from ir_config_parameter where key = '{MARK}'") == '1'
        except Stop:
            return False  # not an Odoo database

    def is_installed(self):
        return self.code.is_ready() and self.is_managed()

    def pid(self):
        """The PID of this instance's Odoo, if it runs. Checked against its command line."""
        try:
            pid = int(self.pid_file.read_text())
            args = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        except (OSError, ValueError):
            return None
        if not alive(pid):
            return None
        wanted = [b'-d', self.database.encode()]
        if any(a.endswith(b'odoo-bin') for a in args) and any(args[i:i + 2] == wanted for i in range(len(args))):
            return pid
        return None

    def status_url(self):
        return f'http://{self.name}.localhost' if addresses_enabled() else f'http://127.0.0.1:{self.port}'

    def open_url(self, user='admin'):
        """The address that opens Odoo already logged in as user, while it runs."""
        try:
            token = self.token_file.read_text().strip()
        except OSError:
            return self.status_url()
        suffix = '' if user == 'admin' else f'&user={user}'
        return f'{self.status_url()}/dashboard/login?token={token}{suffix}'

    def login_users(self):
        """The users of LOGIN_USERS that this database has (demo and portal need demo data)."""
        names = ','.join(f"'{xmlid}'" for xmlid in LOGIN_USERS.values())
        found = psql(self.database, "select d.name from ir_model_data d join res_users u on u.id = d.res_id "
                                    f"where d.module = 'base' and d.model = 'res.users' and d.name in ({names}) "
                                    "and u.active").split()
        return [user for user, xmlid in LOGIN_USERS.items() if xmlid in found]

    def new_login_token(self):
        token = secrets.token_urlsafe(32)
        psql(self.database, f"insert into ir_config_parameter (key, value) values ('{TOKEN_KEY}', '{token}') "
                            f"on conflict (key) do update set value = '{token}'")
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        self.token_file.touch(mode=0o600)
        self.token_file.write_text(token + '\n')

    def server_wide_modules(self):
        """Odoo's default server-wide modules (base,web; also rpc from 19.0), and the autologin add-on."""
        defaults = ['base', 'rpc', 'web'] if (self.code.root / 'odoo' / 'addons' / 'rpc').is_dir() else ['base', 'web']
        return ','.join(defaults + ['dashboard_autologin'])

    def status(self):
        if self.archived:
            state = 'archived'
        elif self.pid():
            state = 'running' if answers(self.port) else 'starting'
        elif not self.is_installed():
            state = 'not installed'
        else:
            state = 'stopped'
        return {'version': self.version, 'name': self.name, 'port': self.port,
                'url': self.status_url(), 'address': f'{self.name}.localhost',
                'database': self.database, 'state': state, 'log': str(self.log_file),
                'apps': self.apps, 'demo': self.demo}

    # --- running Odoo ---

    def odoo_args(self, *extra):
        return [self.code.python, 'odoo-bin', '-d', self.database, f'--db-filter=^{self.database}$',
                f'--addons-path=addons,../enterprise,{ADDONS}', *extra]

    def run_odoo(self, *extra, what):
        """Run Odoo until it exits (install, update), with its output in the log file."""
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        log(f'{what} {self.version} (log: {self.log_file})...')
        try:
            with open(self.log_file, 'a') as out:
                proc = subprocess.run(self.odoo_args(*extra, '--stop-after-init', '--no-http'),
                                      cwd=self.code.root / 'odoo', stdout=out, stderr=subprocess.STDOUT,
                                      stdin=subprocess.DEVNULL, timeout=ODOO_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Stop(f'{what} {self.version} took more than {ODOO_TIMEOUT // 60} minutes. See {self.log_file}.')
        if proc.returncode:
            raise Stop(f'{what} {self.version} failed. See the end of {self.log_file}.')

    def demo_args(self, demo):
        """19.0 and later load demo data only with --with-demo. Older versions load it by default."""
        help_text = subprocess.run([self.code.python, 'odoo-bin', 'server', '--help'], cwd=self.code.root / 'odoo',
                                   capture_output=True, text=True).stdout
        if '--with-demo' in help_text:
            return ['--with-demo'] if demo else []
        return [] if demo else ['--without-demo=all']

    # --- commands ---

    def check_active(self):
        if self.archived:
            raise Stop(f'{self.version} is archived.')

    def install(self, apps, demo):
        self.check_active()
        if self.is_installed():
            return {**self.status(), 'installed': False}
        if self.database_exists() and not self.is_managed():
            raise Stop(f'A database named {self.database} exists, but the dashboard did not create it. '
                       'Rename or delete it first.')
        self.code.setup()
        if not self.database_exists():
            modules = ','.join(dict.fromkeys(BASE_APPS + apps))
            try:
                self.run_odoo('-i', modules, *self.demo_args(demo), what='Creating the database of')
            except Stop:
                if self.database_exists():
                    # This run created the database (the name was free): delete the half-made one.
                    subprocess.run(['dropdb', self.database], capture_output=True)
                    shutil.rmtree(Path.home() / '.local/share/Odoo/filestore' / self.database, ignore_errors=True)
                raise
        psql(self.database, f"insert into ir_config_parameter (key, value) values ('{MARK}', '1') "
                            "on conflict (key) do update set value = '1'")
        self.save_settings(apps=[a for a in dict.fromkeys(apps) if a not in BASE_APPS], demo=demo)
        return {**self.status(), 'installed': True}

    def archive(self):
        """Hide the version: save its database as a snapshot, then delete its code copy and database."""
        if self.archived:
            return {**self.status(), 'archived': False}
        self.stop()
        has_code = (self.code.root / STATE).exists()
        if has_code:
            self.code.check_not_running()
            self.code.check_untouched()  # before deleting anything
        snapshot = None
        if self.is_installed():
            snapshot = self.save_snapshot(time.strftime('Before archiving, %d %b %Y'))
        if self.is_managed():
            self.drop_database()
        if has_code:
            self.code.remove(confirmed=True)
        self.archived = True
        self.save_settings(archived=True)
        return {**self.status(), 'archived': True, 'snapshot': snapshot and snapshot['id']}

    def unarchive(self):
        self.archived = False
        self.save_settings(archived=False)
        return self.status()

    def start(self):
        self.check_active()
        if self.pid():
            return {**self.status(), 'started': False}
        if not self.is_installed():
            raise Stop(f'{self.version} is not installed. Install it first.')
        if port_in_use(self.port):
            raise Stop(f'Port {self.port} is already used by another program. Stop it first.')
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        self.pid_file.parent.mkdir(parents=True, exist_ok=True)
        self.new_login_token()
        with open(self.log_file, 'a') as out:
            proc = subprocess.Popen(
                self.odoo_args('--http-interface=127.0.0.1', '--proxy-mode', f'--http-port={self.port}',
                               f'--gevent-port={self.port + 1000}', f'--load={self.server_wide_modules()}'),
                cwd=self.code.root / 'odoo', stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                start_new_session=True)
        self.pid_file.write_text(f'{proc.pid}\n')
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                self.pid_file.unlink(missing_ok=True)
                raise Stop(f'{self.version} stopped while starting. See the end of {self.log_file}.')
            if answers(self.port):
                return {**self.status(), 'started': True}
            time.sleep(1)
        raise Stop(f'{self.version} did not answer within {START_TIMEOUT} seconds. See {self.log_file}.')

    def stop(self):
        pid = self.pid()
        if not pid:
            self.pid_file.unlink(missing_ok=True)
            return {**self.status(), 'stopped': False}
        for sig, wait in ((signal.SIGTERM, STOP_TIMEOUT), (signal.SIGKILL, 10)):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                break
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline and alive(pid):
                time.sleep(0.5)
            if not alive(pid):
                break
        self.pid_file.unlink(missing_ok=True)
        self.token_file.unlink(missing_ok=True)
        return {**self.status(), 'stopped': True}

    def update(self):
        self.check_active()
        if not self.is_installed():
            raise Stop(f'{self.version} is not installed. Install it first.')
        was_running = bool(self.pid())
        if was_running:
            self.stop()
        changed = self.code.update()['updated']
        if changed:
            self.run_odoo('-u', 'all', what='Updating the database of')
        result = {**self.status(), 'updated': changed}
        if was_running:
            result = {**self.start(), 'updated': changed}
        return result


    def check_installed(self):
        self.check_active()
        if not self.is_installed():
            raise Stop(f'{self.version} is not installed. Install it first.')

    def while_stopped(self, action):
        """Stop Odoo if it runs, do the action, and start Odoo again if it was running."""
        was_running = bool(self.pid())
        if was_running:
            self.stop()
        result = action()
        if was_running:
            result = {**result, **self.start()}
        return result

    # --- apps ---

    def list_apps(self):
        """The apps (application modules) of this version, with their state."""
        self.check_installed()
        rows = psql(self.database, "select name, coalesce(shortdesc->>'en_US', name), state "
                                   "from ir_module_module where application order by 2")
        apps = []
        for line in rows.splitlines():
            name, title, state = line.split('\x1f')
            apps.append({'name': name, 'title': title, 'installed': state == 'installed'})
        return apps

    def install_apps(self, apps):
        self.check_installed()
        apps = list(dict.fromkeys(apps))
        bad = [a for a in apps if not MODULE_NAME.match(a)]
        if bad or not apps:
            raise Stop(f'Not an app name: {", ".join(bad)}.' if bad else 'Choose at least one app.')
        found = psql(self.database, "select name from ir_module_module where name in (%s)"
                     % ','.join(f"'{a}'" for a in apps)).split()
        missing = [a for a in apps if a not in found]
        if missing:
            raise Stop(f'{self.version} has no app named {", ".join(missing)}.')

        def install():
            self.run_odoo('-i', ','.join(apps), what='Installing apps on')
            self.save_settings(apps=list(dict.fromkeys(self.apps + apps)))
            return {**self.status(), 'installed_apps': apps}
        return self.while_stopped(install)

    # --- database ---

    def drop_database(self):
        if self.database_exists():
            if not self.is_managed():
                raise Stop(f'{self.database} was not created by the dashboard. It was not deleted.')
            proc = subprocess.run(['dropdb', self.database], capture_output=True, text=True)
            if proc.returncode:
                raise Stop(f'Could not delete {self.database}: {proc.stderr.strip()} '
                           'Close any other program that uses it.')
        shutil.rmtree(self.filestore, ignore_errors=True)

    def reset(self, keep_apps=True):
        """Delete the database and create it again, with demo data and the saved apps."""
        self.check_installed()
        apps = self.apps if keep_apps else []

        def reset():
            backup = self.save_snapshot(AUTOMATIC + 'reset', automatic=True)
            self.drop_database()
            try:
                result = self.install(apps, self.demo)
            except Stop as error:
                raise Stop(f'{error} The old database is in the snapshot "{backup["label"]}".')
            return {**result, 'reset': True}
        return self.while_stopped(reset)

    # --- snapshots ---

    def snapshots(self):
        found = []
        if self.snapshot_dir.is_dir():
            for folder in self.snapshot_dir.iterdir():
                info_file = folder / 'info.json'
                if SNAPSHOT_ID.match(folder.name) and info_file.exists():
                    found.append(json.loads(info_file.read_text()))
        return sorted(found, key=lambda info: info['id'], reverse=True)

    def snapshot_folder(self, snapshot_id):
        folder = self.snapshot_dir / snapshot_id
        if not SNAPSHOT_ID.match(snapshot_id) or not (folder / 'info.json').exists():
            raise Stop(f'{self.version} has no snapshot {snapshot_id}.')
        return folder

    def save_snapshot(self, label='', automatic=False, keep=None):
        """Save the database (pg_dump) and its files. Works while Odoo runs."""
        self.check_installed()
        label = ' '.join(label.split())[:80] or time.strftime('Snapshot of %d %b %Y, %H:%M')
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        snapshot_id, n = time.strftime('%Y%m%d-%H%M%S'), 1
        while (self.snapshot_dir / snapshot_id).exists() or (self.snapshot_dir / f'.{snapshot_id}').exists():
            n += 1
            snapshot_id = f'{time.strftime("%Y%m%d-%H%M%S")}-{n}'
        temp = self.snapshot_dir / f'.{snapshot_id}'
        temp.mkdir()
        try:
            dump = subprocess.run(['pg_dump', '-Fc', '--no-owner', '--no-acl', '-f', str(temp / 'database.dump'),
                                   self.database], capture_output=True, text=True)
            if dump.returncode:
                raise Stop(f'Could not save the database: {dump.stderr.strip()}')
            if self.filestore.is_dir():
                subprocess.run(['tar', '-cf', str(temp / 'filestore.tar'), '-C', str(self.filestore), '.'],
                               check=True, capture_output=True)
            info = {'id': snapshot_id, 'label': label, 'automatic': automatic, 'version': self.version,
                    'created': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'apps': self.apps, 'demo': self.demo,
                    'code': self.code_commits(),
                    'size': sum(p.stat().st_size for p in temp.iterdir())}
            (temp / 'info.json').write_text(json.dumps(info, indent=2) + '\n')
            temp.rename(self.snapshot_dir / snapshot_id)
        finally:
            shutil.rmtree(temp, ignore_errors=True)
        if automatic:
            for old in self.snapshots():
                if old['automatic'] and old['id'] not in (snapshot_id, keep):
                    shutil.rmtree(self.snapshot_dir / old['id'])
        return info

    def delete_snapshot(self, snapshot_id):
        shutil.rmtree(self.snapshot_folder(snapshot_id))
        return {'deleted': snapshot_id}

    def restore_snapshot(self, snapshot_id):
        """Replace the database with a snapshot. Updates it if the code changed since the snapshot."""
        self.check_installed()
        folder = self.snapshot_folder(snapshot_id)
        info = json.loads((folder / 'info.json').read_text())
        if info['version'] != self.version:
            raise Stop(f'Snapshot {snapshot_id} is of {info["version"]}, not {self.version}.')

        def restore():
            backup = self.save_snapshot(AUTOMATIC + 'restore', automatic=True, keep=snapshot_id)
            self.drop_database()
            try:
                subprocess.run(['createdb', self.database], check=True, capture_output=True, text=True)
                proc = subprocess.run(['pg_restore', '--no-owner', '--no-acl', '-d', self.database,
                                       str(folder / 'database.dump')], capture_output=True, text=True)
                if proc.returncode or not self.is_managed():
                    raise Stop(f'Could not restore the database: {proc.stderr.strip()[-500:]}')
                if (folder / 'filestore.tar').exists():
                    self.filestore.mkdir(parents=True)
                    subprocess.run(['tar', '-xf', str(folder / 'filestore.tar'), '-C', str(self.filestore)],
                                   check=True, capture_output=True)
            except (Stop, subprocess.CalledProcessError) as error:
                message = error if isinstance(error, Stop) else f'Restore failed: {error.stderr or error}'
                raise Stop(f'{message} The database before the restore is in the snapshot "{backup["label"]}".')
            self.save_settings(apps=info.get('apps', []), demo=info.get('demo', True))
            updated = info.get('code') != self.code_commits()
            if updated:
                self.run_odoo('-u', 'all', what='Updating the restored database of')
            return {**self.status(), 'restored': snapshot_id, 'updated': updated}
        return self.while_stopped(restore)


def change_config(workspace, change):
    """Change instances.json with change(config), safely if two actions run at once."""
    path = workspace / 'dashboard' / 'instances.json'
    load_config(workspace)  # creates it the first time
    with open(path.with_suffix('.lock'), 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = json.loads(path.read_text())
        result = change(config)
        temp = path.with_suffix('.tmp')
        temp.write_text(json.dumps(config, indent=2) + '\n')
        temp.replace(path)
    return result


def update_entry(workspace, version, changes):
    """Change one version's settings in instances.json."""
    def change(config):
        for entry in config['versions']:
            if entry['version'] == version:
                entry.update(changes)
    change_config(workspace, change)


def remote_branches(workspace, pattern):
    """The branches matching pattern (such as saas-*) that exist in both odoo and enterprise."""
    found = None
    for name in REPOS:
        repo = workspace / name
        if not (repo / '.git').exists():
            raise Stop(f'{repo} is missing. Complete the one-time setup first.')
        lines = git(repo, 'ls-remote', '--heads', Version.remote(repo, name), f'refs/heads/{pattern}')
        branches = {line.split('refs/heads/', 1)[1] for line in lines.splitlines() if 'refs/heads/' in line}
        found = branches if found is None else found & branches
    return found


def saas_key(version):
    match = re.fullmatch(r'saas-(\d+)\.(\d+)', version)
    return (int(match.group(1)), int(match.group(2))) if match else None


def add_version(workspace, version, check_branch=True):
    """Add a version at the next port, not installed yet."""
    if not VERSION_RE.fullmatch(version):
        raise Stop(f'{version!r} is not a version such as 20.0, saas-19.4 or master.')

    def check_new(config):
        for entry in config['versions']:
            if entry['version'] == version:
                raise Stop(f'{version} is already on the dashboard'
                           + (' (archived: unarchive it).' if entry.get('archived') else '.'))

    check_new(load_config(workspace))
    if check_branch and version not in remote_branches(workspace, version):
        raise Stop(f'odoo and enterprise have no branch named {version}.')

    def change(config):
        check_new(config)  # again, in case it was added meanwhile
        port = max([config['dashboard_port']] + [v['port'] for v in config['versions']]) + 1
        entry = {'version': version, 'port': port}
        config['versions'].append(entry)
        return entry
    return change_config(workspace, change)


def check_new_versions(workspace):
    """Add the saas versions that are newer than the newest one on the list. Returns them."""
    known = [saas_key(v['version']) for v in load_config(workspace)['versions'] if saas_key(v['version'])]
    branches = sorted((b for b in remote_branches(workspace, 'saas-*') if saas_key(b)), key=saas_key)
    if not known:
        new = branches[-1:]  # a list without saas versions only gets the newest one
    else:
        new = [b for b in branches if saas_key(b) > max(known)]
    for version in new:
        add_version(workspace, version, check_branch=False)
    return new


def addresses_enabled():
    return CADDY_FILE.exists() and os.access(CADDY_FILE, os.W_OK) and shutil.which('caddy') is not None


def caddy_sites(config):
    """Caddy's list of addresses: the dashboard, then every version that isn't archived."""
    sites = [('odoo', config['dashboard_port'])]
    sites += [(address_name(v['version']), v['port']) for v in config['versions'] if not v.get('archived')]
    blocks = [f'http://{name}.localhost {{\n\tbind 127.0.0.1 [::1]\n\treverse_proxy 127.0.0.1:{port}\n}}\n'
              for name, port in sites]
    return '# Written by odoo-writer-setup/scripts/odoo-dashboard/instances.py. Changes are overwritten.\n\n' \
        + '\n'.join(blocks)


def sync_addresses(config):
    """Write Caddy's list of addresses and reload Caddy, if Caddy is set up and the list changed."""
    if not addresses_enabled():
        return False
    text = caddy_sites(config)
    if CADDY_FILE.read_text() == text:
        return True
    CADDY_FILE.write_text(text)
    proc = subprocess.run(['caddy', 'reload', '--config', str(CADDY_MAIN), '--adapter', 'caddyfile'],
                          capture_output=True, text=True)
    if proc.returncode:
        raise Stop(f'Caddy refused the new addresses: {proc.stderr.strip()[-500:]}')
    return True


def load_config(workspace):
    path = workspace / 'dashboard' / 'instances.json'
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'dashboard_port': DASHBOARD_PORT, 'versions': DEFAULT_VERSIONS}, indent=2) + '\n')
    config = json.loads(path.read_text())
    ports = [config['dashboard_port']] + [v['port'] for v in config['versions']]
    if len(set(ports)) != len(ports):
        raise Stop(f'Two versions share a port in {path}.')
    return config


def find(workspace, config, version):
    for entry in config['versions']:
        if entry['version'] == version:
            return Instance(workspace, entry)
    known = ', '.join(v['version'] for v in config['versions'])
    raise Stop(f'{version} is not on the dashboard. Versions: {known}.')


def print_table(rows):
    print(f'{"VERSION":<11}{"PORT":<6}{"STATE":<15}ADDRESS')
    for r in rows:
        print(f'{r["version"]:<11}{r["port"]:<6}{r["state"]:<15}{r["url"]}')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--workspace', type=Path, default=Path.home() / 'Documents' / 'odoo')
    commands = parser.add_subparsers(dest='command', required=True)
    status = commands.add_parser('status')
    status.add_argument('--json', action='store_true')
    commands.add_parser('check-new')
    for name in ('install', 'start', 'stop', 'update', 'apps', 'reset', 'snapshots', 'snapshot', 'restore',
                 'delete-snapshot', 'add', 'archive', 'unarchive'):
        command = commands.add_parser(name)
        command.add_argument('version')
        if name == 'install':
            command.add_argument('--apps', default='', help='technical names, for example sale,mrp')
            command.add_argument('--no-demo', action='store_true')
        elif name == 'apps':
            command.add_argument('--install', default='', help='technical names, for example sale,mrp')
        elif name == 'reset':
            command.add_argument('--no-apps', action='store_true', help="don't install the saved apps again")
        elif name == 'snapshot':
            command.add_argument('--label', default='')
        elif name in ('restore', 'delete-snapshot'):
            command.add_argument('id')
    args = parser.parse_args()
    workspace = args.workspace.expanduser().resolve()
    try:
        config = load_config(workspace)
        sync_addresses(config)
        if args.command == 'status':
            rows = [Instance(workspace, entry).status() for entry in config['versions']]
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                print_table(rows)
            return
        if args.command == 'check-new':
            print(json.dumps({'added': check_new_versions(workspace)}, indent=2))
            return
        if args.command == 'add':
            add_version(workspace, args.version)
            config = load_config(workspace)
            sync_addresses(config)
        instance = find(workspace, config, args.version)
        if args.command == 'add':
            result = instance.status()
        elif args.command == 'install':
            result = instance.install([a for a in args.apps.split(',') if a], not args.no_demo)
        elif args.command == 'apps':
            names = [a for a in args.install.split(',') if a]
            result = instance.install_apps(names) if names else instance.list_apps()
        elif args.command == 'reset':
            result = instance.reset(keep_apps=not args.no_apps)
        elif args.command == 'snapshots':
            result = instance.snapshots()
        elif args.command == 'snapshot':
            result = instance.save_snapshot(args.label)
        elif args.command == 'restore':
            result = instance.restore_snapshot(args.id)
        elif args.command == 'delete-snapshot':
            result = instance.delete_snapshot(args.id)
        else:
            result = getattr(instance, args.command)()
    except Stop as error:
        sys.exit(f'ERROR: {error}')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
