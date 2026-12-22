#!/usr/bin/env python3
"""Smoke test of the Odoo dashboard against the real Odoo versions on this laptop.

The unit tests (test_*.py, run in CI) use a fake Odoo. This test uses the real ones, to catch what
changes between Odoo versions and in the browser. Run it after changing scripts/odoo-dashboard/,
and after a new Odoo version is added:

    python3 test/odoo-dashboard/smoke_test.py                  # every installed version
    python3 test/odoo-dashboard/smoke_test.py --versions 19.0  # only some
    python3 test/odoo-dashboard/smoke_test.py --destructive 19.0 --browser

By default it changes nothing: each version is left running or stopped as it was found. It
needs the addresses (Caddy) and uses the dashboard at http://odoo.localhost, which it starts
if it isn't running.

--destructive <version> also tests Snapshot, Reset and Restore on that version. It saves the
database first and restores it at the end, so the data ends as it was, but the version's
automatic snapshot ("Automatic, before ...") is replaced.

--browser also clicks through the page in Chromium (Playwright). It needs node and a
Playwright download, such as the one from `npx playwright install chromium`; it is skipped
without them.
"""

import argparse
import glob
import http.cookiejar
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / 'scripts' / 'odoo-dashboard'
sys.path.insert(0, str(SCRIPTS))
import instances  # noqa: E402

DASHBOARD = 'http://odoo.localhost'
results = []


def check(name, ok, detail=''):
    results.append(ok)
    print(f'{"PASS" if ok else "FAIL"}  {name}{f"  ({detail})" if detail and not ok else ""}', flush=True)
    return ok


# --- HTTP ---

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(url, data=None, headers=None, method=None, jar=None, follow=True):
    """Returns (status, final URL, body). Never raises on HTTP errors."""
    handlers = [urllib.request.HTTPCookieProcessor(jar)] if jar is not None else []
    if not follow:
        handlers.append(NoRedirect())
    opener = urllib.request.build_opener(*handlers)
    body = json.dumps(data).encode() if isinstance(data, (dict, list)) else data
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with opener.open(req, timeout=60) as response:
            return response.status, response.url, response.read().decode(errors='replace')
    except urllib.error.HTTPError as error:
        return error.code, url, error.read().decode(errors='replace')


def api(path, params=None):
    return request(DASHBOARD + path, params if params is not None else {},
                   {'X-Odoo-Dashboard': '1', 'Content-Type': 'application/json'})


def status():
    return {v['version']: v for v in json.loads(request(DASHBOARD + '/api/status')[2])['versions']}


def wait_idle(version, timeout=900):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = status()[version]
        if not row['busy']:
            return row
        time.sleep(2)
    raise TimeoutError(f'{version} stayed busy for {timeout} s')


def run_action(action, version, params=None, timeout=900):
    code, _, body = api(f'/api/{action}/{version}', params)
    if code != 202:
        return {'error': body}
    return wait_idle(version, timeout)


def session_info(base, jar):
    _, _, body = request(base + '/web/session/get_session_info', {}, {'Content-Type': 'application/json'}, jar=jar)
    try:
        return json.loads(body).get('result') or {}
    except ValueError:
        return {}


def call_kw(base, jar, model, method, args, kwargs=None):
    _, _, body = request(base + '/web/dataset/call_kw', {
        'jsonrpc': '2.0', 'method': 'call',
        'params': {'model': model, 'method': method, 'args': args, 'kwargs': kwargs or {}}},
        {'Content-Type': 'application/json'}, jar=jar)
    reply = json.loads(body)
    if 'error' in reply:
        raise RuntimeError(reply['error'].get('data', {}).get('message') or reply['error'])
    return reply['result']


def admin_jar(row):
    jar = http.cookiejar.CookieJar()
    request(row['open_urls']['admin'], jar=jar)
    return jar


# --- checks ---

def check_dashboard():
    print('\n== Dashboard')
    check('page loads', request(DASHBOARD + '/')[0] == 200)
    check('POST without the dashboard header is refused', request(DASHBOARD + '/api/stop/19.0', b'{}')[0] == 403)
    check('another Host is refused (DNS rebinding)',
          request('http://127.0.0.1:8060/api/status', headers={'Host': 'evil.example'})[0] == 403)
    check('cross-site preflight is refused', request(DASHBOARD + '/api/stop/19.0', method='OPTIONS',
                                                     headers={'Origin': 'http://evil.example'})[0] == 403)
    code, _, body = api('/api/add-version', {'version': '19.0; rm -rf'})
    check('Add refuses a name that is not a version', code == 409 and 'is not a version' in body, body)
    code, _, body = api('/api/add-version', {'version': 'saas-9.9'})
    check('Add refuses a branch that does not exist', code == 409 and 'no branch named' in body, body)


def check_version(version):
    print(f'\n== {version}')
    row = status()[version]
    was_running = row['state'] == 'running'
    if not was_running:
        row = run_action('start', version, timeout=300)
        if not check('starts', row.get('state') == 'running', row.get('error')):
            return
    base = row['url']
    check('answers at its address', request(base + '/web/login')[0] == 200, base)

    users = set(row['open_urls'])
    check('Open as: admin, demo and portal (and light from 20.0)',
          {'admin', 'demo', 'portal'} <= users <= set(instances.LOGIN_USERS), sorted(users))
    for user, url in row['open_urls'].items():
        jar = http.cookiejar.CookieJar()
        _, final, _ = request(url, jar=jar)
        info = session_info(base, jar)
        path = final[len(base):]
        landing = path == '/odoo' if user != 'portal' else path in ('/my', '/web/login_successful')
        check(f'Open as {user}: logged in, lands on {path}', info.get('username') == user and landing,
              f'user {info.get("username")}, {final}')

    token_url = row['open_urls']['admin']
    _, final, _ = request(token_url.replace('token=', 'token=wrong'), jar=http.cookiejar.CookieJar())
    check('a wrong token gets the login page', final.endswith('/web/login'), final)
    _, final, _ = request(token_url + '&user=root', jar=http.cookiejar.CookieJar())
    check('an unknown user gets the login page', final.endswith('/web/login'), final)

    if not was_running:
        row = run_action('stop', version, timeout=120)
        check('stops, and frees its port', row.get('state') == 'stopped' and not instances.port_in_use(row['port']),
              row.get('error'))


def check_side_by_side(versions):
    """Two versions logged in at once in one browser: each address keeps its own login."""
    rows = [status()[v] for v in versions[:2]]
    if len(rows) < 2 or any(r['state'] != 'running' for r in rows):
        return
    print('\n== Side by side')
    jar = http.cookiejar.CookieJar()
    for r in rows:
        request(r['open_urls']['admin'], jar=jar)
    users = [session_info(r['url'], jar).get('username') for r in rows]
    check(f'{rows[0]["version"]} and {rows[1]["version"]} stay logged in together', users == ['admin', 'admin'], users)


def check_destructive(version):
    print(f'\n== Snapshot, Reset and Restore on {version}')
    if status()[version]['state'] != 'running':
        run_action('start', version, timeout=300)
    row = status()[version]
    before = run_action('snapshot', version, {'label': 'Smoke test: before'})
    if not check('saves a snapshot', before.get('done') == 'Snapshot saved.', before.get('error')):
        return
    snapshots = json.loads(request(f'{DASHBOARD}/api/snapshots/{version}')[2])
    original = next(s['id'] for s in snapshots if s['label'] == 'Smoke test: before')
    jar = admin_jar(row)
    partner = call_kw(row['url'], jar, 'res.partner', 'create', [{'name': 'Smoke test contact'}])
    run_action('snapshot', version, {'label': 'Smoke test: with contact'})
    snapshots = json.loads(request(f'{DASHBOARD}/api/snapshots/{version}')[2])
    with_contact = next(s['id'] for s in snapshots if s['label'] == 'Smoke test: with contact')

    def contact_exists():
        r = status()[version]
        return bool(call_kw(r['url'], admin_jar(r), 'res.partner', 'search_count', [[('id', '=', partner)]]))

    row = run_action('reset', version, {'keep_apps': True}, timeout=1800)
    check('Reset deletes the contact', row.get('done') == 'Reset done.' and not contact_exists(), row.get('error'))
    row = run_action('restore', version, {'id': with_contact}, timeout=1800)
    check('Restore brings the contact back', row.get('done') == 'Snapshot restored.' and contact_exists(),
          row.get('error'))
    row = run_action('restore', version, {'id': original}, timeout=1800)
    check('the data is back as it was', row.get('done') == 'Snapshot restored.' and not contact_exists(),
          row.get('error'))
    for snapshot_id in (original, with_contact):
        run_action('delete-snapshot', version, {'id': snapshot_id})


def check_quick_test(version):
    print(f'\n== Quick test of {version}')
    workspace = Path.home() / 'Documents' / 'odoo'
    if instances.load_config(workspace).get('test_apps') is None:
        print('SKIP  no apps chosen for quick tests yet (the dashboard asks the writer)')
        return
    proc = subprocess.run([sys.executable, '-I', str(SCRIPTS / 'instances.py'), 'test', version],
                          capture_output=True, text=True, timeout=900)
    if not check('starts', proc.returncode == 0, proc.stderr.strip()[-300:]):
        return
    test = json.loads(proc.stdout)
    try:
        jar = http.cookiejar.CookieJar()
        _, final, _ = request(test['open_url'], jar=jar)
        info = session_info(test['url'], jar)
        check(f'opens logged in at {test["url"]}', info.get('username') == 'admin' and final.endswith('/odoo'), final)
        check('runs on its own copy of the template', info.get('db') == test['database'], info.get('db'))
        check('is listed on the dashboard', test['id'] in [t['id'] for t in json.loads(
            request(DASHBOARD + '/api/status')[2])['tests']])
    finally:
        instances.stop_test(workspace, test['id'])
    check('test-stop deletes the copy', not instances.Instance(
        workspace, {'version': version, 'port': test['port']}, 'test', test['id']).database_exists()
        and not instances.port_in_use(test['port']))


def find_playwright():
    cores = sorted(glob.glob(str(Path.home() / '.npm/_npx/*/node_modules/playwright-core')))
    chromes = sorted(glob.glob(str(Path.home() / '.cache/ms-playwright/chromium-*/chrome-linux*/chrome')))
    return (cores[-1], chromes[-1]) if cores and chromes and subprocess.run(
        ['which', 'node'], capture_output=True).returncode == 0 else None


def check_browser(version):
    print(f'\n== Browser ({version})')
    found = find_playwright()
    if not found:
        print('SKIP  no Playwright found (run: npx playwright install chromium)')
        return
    if status()[version]['state'] != 'running':
        run_action('start', version, timeout=300)
    proc = subprocess.run(['node', str(HERE / 'browser_check.js'), *found, version],
                          capture_output=True, text=True, timeout=600)
    for line in proc.stdout.splitlines():
        status_word, _, name = line.partition('  ')
        if status_word in ('PASS', 'FAIL'):
            check(name, status_word == 'PASS')
    if proc.returncode and 'FAIL' not in proc.stdout:
        check('browser check runs', False, proc.stderr.strip()[-500:])


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--versions', nargs='*', help='default: every installed version')
    parser.add_argument('--destructive', metavar='VERSION', help='also test Snapshot, Reset and Restore on it')
    parser.add_argument('--browser', action='store_true', help='also click through the page in Chromium')
    args = parser.parse_args()
    workspace = Path.home() / 'Documents' / 'odoo'

    if not instances.addresses_enabled():
        sys.exit('The addresses (Caddy) are not set up. Run setup.sh first.')
    dashboard = None
    if request(DASHBOARD + '/api/status')[0] != 200:
        print('Starting the dashboard for the test...')
        dashboard = subprocess.Popen([sys.executable, '-I', str(SCRIPTS / 'dashboard.py')],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(3)
    started_here = []
    try:
        rows = status()
        versions = args.versions or [v for v, r in rows.items() if r['state'] in ('running', 'stopped')]
        print('Versions:', ', '.join(versions))
        check_dashboard()
        for version in versions:
            if rows[version]['state'] != 'running':
                started_here.append(version)
            check_version(version)
        for version in versions[:2]:  # side by side needs two running versions
            if status()[version]['state'] != 'running':
                run_action('start', version, timeout=300)
        check_side_by_side(versions)
        if versions:
            check_quick_test(versions[0])
        if args.browser and versions:
            check_browser(versions[0])
        if args.destructive:
            if status()[args.destructive]['state'] != 'running' and args.destructive not in started_here:
                started_here.append(args.destructive)
            check_destructive(args.destructive)
    finally:
        for version in started_here:
            if status()[version]['state'] == 'running':
                run_action('stop', version, timeout=120)
        if dashboard:
            dashboard.terminate()
    failed = results.count(False)
    print(f'\n{len(results) - failed} passed, {failed} failed')
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
