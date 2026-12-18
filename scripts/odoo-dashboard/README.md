# Odoo dashboard scripts

These scripts run several Odoo versions on your laptop, each at a fixed port. The dashboard
page and Claude both use them, so they always act the same way.

| Address | Port | Version |
| --- | --- | --- |
| http://odoo.localhost | 8060 | the dashboard |
| http://odoo20.localhost | 8061 | 20.0 |
| http://master.localhost | 8062 | master (archived at the start) |
| http://odoo19.localhost | 8063 | 19.0 |
| http://odoo18.localhost | 8064 | 18.0 |
| http://saas-20-1.localhost | 8065 | saas-20.1 |

Each version has its own address, so you can stay logged in to several versions at once. The
addresses need Caddy, which `setup.sh` installs. Without it, use `http://127.0.0.1:<port>`, and
only one version at a time keeps you logged in.

The list is in `~/Documents/odoo/dashboard/instances.json`. It's created with these defaults
the first time you run `instances.py`.

## Dashboard

```bash
python3 ~/Documents/odoo/odoo-writer-setup/scripts/odoo-dashboard/dashboard.py
```

Then open http://odoo.localhost. Each version has **Start**, **Stop** and **Open**. Keep the
terminal open while you use it, and press `Ctrl+C` to close the dashboard. Odoo versions that are
running keep running.

The dashboard only answers on this laptop, and only its own page can start or stop a version.

## Command line

```bash
cd ~/Documents/odoo/odoo-writer-setup/scripts/odoo-dashboard
python3 instances.py status             # every version and whether it runs
python3 instances.py install 19.0       # download 19.0 and create its database with demo data
python3 instances.py start 19.0         # then open http://odoo19.localhost
python3 instances.py stop 19.0
python3 instances.py update 19.0        # get the latest 19.0 code and update the database
```

`install` takes a few minutes and about 2.4 GB of disk space per version. Add `--apps sale,mrp`
to install apps, or `--no-demo` to skip demo data.

## Where things are

- Code: `~/Documents/odoo/versions/<version>/`, one copy per version. The main `odoo` and
  `enterprise` folders are never used or changed.
- Databases: `dashboard_odoo20`, `dashboard_odoo19`, `dashboard_saas_20_1`, and so on. The
  scripts only change databases they created.
- Logs: `~/Documents/odoo/dashboard/logs/<name>.log`.
- Addresses: `/etc/caddy/odoo-dashboard.caddy`. `instances.py` rewrites it each time it runs, so
  don't edit it by hand.

## Requirements

- The one-time setup in [Run Odoo locally](../../docs/local-odoo-instance.md): PostgreSQL, and
  `odoo` and `enterprise` cloned in `~/Documents/odoo/`.
- `uv` and Caddy, installed by `setup.sh`.
- Linux.

## Tests

```bash
python3 test/odoo-dashboard/test_instances.py
python3 test/odoo-dashboard/test_odoo_versions.py
python3 test/odoo-dashboard/test_dashboard.py
```

They use a fake Odoo and a fake PostgreSQL, so they need no network and run in seconds.
