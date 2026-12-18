#!/usr/bin/env python3
"""Install, start, stop and update the dashboard's Odoo versions, each on its own fixed port.

    instances.py status [--json]                     every version, its port and whether it runs
    instances.py install <version> [--apps a,b] [--no-demo]
                                                     download the code and create the database
    instances.py start <version>                     start it in the background
    instances.py stop <version>                      stop it
    instances.py update <version>                    get the latest code and update the database

The list of versions is in ~/Documents/odoo/dashboard/instances.json. It is created with the
team's defaults the first time. Each version runs from its own code copy in
~/Documents/odoo/versions/<version>/ (see odoo_versions.py), never from the main odoo and
enterprise folders, and uses its own database, named dashboard_<name>.

Each version also gets an address with no port, such as http://odoo20.localhost: Caddy (installed
by setup.sh) forwards it to the version's port. This script writes Caddy's list of addresses,
/etc/caddy/odoo-dashboard.caddy, whenever it runs. Without Caddy, use http://127.0.0.1:<port>.

This script only touches what it made: version folders made by odoo_versions.py, databases
marked as dashboard databases, and Odoo processes it started (it checks their command line).
"""

import argparse
import json
import os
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
from odoo_versions import Stop, Version, log  # noqa: E402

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
START_TIMEOUT = 300
STOP_TIMEOUT = 60
ODOO_TIMEOUT = 3600
CADDY_MAIN = Path('/etc/caddy/Caddyfile')
CADDY_FILE = Path(os.environ.get('ODOO_DASHBOARD_CADDY_FILE', '/etc/caddy/odoo-dashboard.caddy'))


def address_name(version):
    """20.0 -> odoo20, saas-20.1 -> saas-20-1, master -> master."""
    if version.endswith('.0') and version[:-2].isdigit():
        return 'odoo' + version[:-2]
    return version.replace('.', '-')


def psql(db, sql):
    proc = subprocess.run(['psql', '-X', '-d', db, '-tAc', sql], capture_output=True, text=True)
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
        self.version = entry['version']
        self.port = entry['port']
        self.archived = entry.get('archived', False)
        self.name = address_name(self.version)
        self.database = 'dashboard_' + self.name.replace('-', '_')
        self.code = Version(workspace, self.version)
        state = workspace / 'dashboard'
        self.log_file = state / 'logs' / f'{self.name}.log'
        self.pid_file = state / 'run' / f'{self.name}.pid'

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
                'database': self.database, 'state': state, 'log': str(self.log_file)}

    # --- running Odoo ---

    def odoo_args(self, *extra):
        return [self.code.python, 'odoo-bin', '-d', self.database, f'--db-filter=^{self.database}$',
                '--addons-path=addons,../enterprise', *extra]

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
        return {**self.status(), 'installed': True}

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
        with open(self.log_file, 'a') as out:
            proc = subprocess.Popen(
                self.odoo_args('--http-interface=127.0.0.1', '--proxy-mode', f'--http-port={self.port}',
                               f'--gevent-port={self.port + 1000}'),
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
    for name in ('install', 'start', 'stop', 'update'):
        command = commands.add_parser(name)
        command.add_argument('version')
        if name == 'install':
            command.add_argument('--apps', default='', help='technical names, for example sale,mrp')
            command.add_argument('--no-demo', action='store_true')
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
        instance = find(workspace, config, args.version)
        if args.command == 'install':
            result = instance.install([a for a in args.apps.split(',') if a], not args.no_demo)
        else:
            result = getattr(instance, args.command)()
    except Stop as error:
        sys.exit(f'ERROR: {error}')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
