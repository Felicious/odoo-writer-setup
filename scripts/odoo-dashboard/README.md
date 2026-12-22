# Odoo dashboard scripts

These scripts run several Odoo versions on your laptop, each at a fixed port. The dashboard
page and Claude both use them, so they always act the same way.

| Address | Port | Version |
| --- | --- | --- |
| http://odoo.localhost | 8060 | the dashboard |
| http://odoo20.localhost | 8061 | 20.0 |
| http://master.localhost | 8062 | master (unstable, archived at the start) |
| http://odoo19.localhost | 8063 | 19.0 |
| http://odoo18.localhost | 8064 | 18.0 |
| http://saas-20-1.localhost | 8065 | saas-20.1 |
| http://odoo20-test1.localhost | 8100 and up | quick tests |

New versions get the next free port, skipping 8069 to 8079: `/start-odoo` uses those.

Each version has its own address, so you can stay logged in to several versions at once. The
addresses need Caddy, which `setup.sh` installs. Without it, use `http://127.0.0.1:<port>`, and
only one version at a time keeps you logged in.

The list is in `.odoo-dashboard/instances.json`, at the top of this repo (git ignores it). It's
created with these defaults the first time you run `instances.py`. master is marked **Unstable**: it changes every day and can
break.

## Dashboard

Open http://odoo.localhost. The dashboard starts by itself when you log in: `setup.sh` installs it
as a background service (`odoo-dashboard`). It uses almost no memory or CPU. The Odoo versions only
start when you click **Start**, and stay running until you click **Stop**, restart the laptop or
log out. Locking the screen or putting the laptop to sleep doesn't stop them.

If the page doesn't load:

```bash
systemctl --user status odoo-dashboard     # is it running?
journalctl --user -u odoo-dashboard -n 50  # its last messages
systemctl --user restart odoo-dashboard    # running Odoo versions keep running
```

Without the service (for example on a laptop without systemd), start it by hand and keep the
terminal open: `python3 ~/Documents/odoo/odoo-writer-setup/scripts/odoo-dashboard/dashboard.py`. Each version has **Start**, **Stop** and **Open**. **Open** goes
straight to the Odoo home screen, logged in as admin. The link holds a secret code that changes
each time the version starts, so no other website can use it. Opened any other way, such as
http://odoo19.localhost, Odoo shows its usual login page (admin, admin).

The **▾** next to **Open** opens the version as another user of the demo data:

| User | Who |
| --- | --- |
| admin | administrator |
| demo | internal user |
| light | internal user with basic access only (20.0 and later) |
| portal | portal user (opens the portal if the Portal app is installed) |

Each address holds one login per browser, so opening a version as demo logs out admin there. To
use two users side by side, open one of them in a private window. demo and light only see the
apps that are installed: in a database without apps, their home screen is empty.

Each version also has:

- **Apps**: install apps, with their demo data. The version stops during the install and starts
  again after.
- **Snapshots**: save the database and its files as they are now, with a name, and restore it
  later. A snapshot keeps every change you made, including records you created by hand.
- **Update**: download the latest code of the version and update its database. Your changes and
  the demo data are kept, and the database is saved first as an automatic snapshot.
- **Reset**: delete the database and create a new one with demo data, with or without the apps
  you installed. To start without demo data, use **▾** next to the Reset button.

- **Install**: for a version that isn't installed yet. It downloads about 2.4 GB and takes a few
  minutes, and loads demo data. To install without demo data, use **▾** next to **Install**.
- **Hide**: stop a version and take it off the list and its address. Its code and database stay.
  Hidden versions are listed at the bottom of the page, where **Show** brings them back.
- **Archive**: for a version you rarely use. It saves the database as a snapshot named "Before
  archiving", then deletes the version's code and database, which frees about 2 GB. Archived
  versions are listed at the bottom of the page. **Unarchive** downloads the code again and brings
  the database back from that snapshot, updated to the latest code.

When a newer saas version is on the list (the dashboard adds them once a day), the older saas
versions show **Move to saas-…**. It installs the newer version with the same apps and demo data
setting (if it isn't installed yet), starts it if the older one was running, and hides the older
one. Your changes in the older version aren't copied: data can't move from one version to
another.

## Quick tests

Claude's workflows often need Odoo for a minute to check one thing. A quick test copies the
version's template (a database with demo data and the 2 to 5 apps you test with most) and starts
the copy at its own address, such as http://odoo20-test1.localhost, in about 2 seconds. It never
changes your databases. When the check is done, Claude stops it, which deletes the copy.

- The dashboard asks which apps you test with most, the first time. Change them under **Quick
  tests**, next to **Default installed apps & demo data**, which rebuilds the templates.
- A template is built the first time a version is tested, and again after it's updated or its
  apps change. That takes about a minute.
- Running quick tests are listed under **Quick tests**, with **Open** and **Stop and delete**.
- In a prompt: `/start-odoo 20.0 quick`. In a script: `instances.py test 20.0`, then
  `instances.py test-stop <id>`.

To add a version that isn't on the list, such as `saas-19.4`, type it under **Add a version**. It
gets the next free port. New saas versions (saas-20.2 and later) are added automatically: the
dashboard checks GitHub when it starts and once a day.

Reset and Restore first save the current database as an automatic snapshot ("Automatic, before
reset" or "Automatic, before restore"), so a click by mistake can be undone. Only the latest
automatic snapshot is kept.

If the code changed since a snapshot was saved, Restore also updates the database to the new
code (`-u all`). Records you created and changes to demo data are kept.


The dashboard only answers on this laptop, and only its own page can start or stop a version.

## Command line

```bash
cd ~/Documents/odoo/odoo-writer-setup/scripts/odoo-dashboard
python3 instances.py status             # every version and whether it runs
python3 instances.py install 19.0       # download 19.0 and create its database with demo data
python3 instances.py start 19.0         # then open http://odoo19.localhost
python3 instances.py stop 19.0
python3 instances.py update 19.0        # get the latest 19.0 code and update the database
python3 instances.py apps 19.0 --install sale,mrp
python3 instances.py snapshot 19.0 --label "Before the MRP video"
python3 instances.py snapshots 19.0     # list them, with their ids
python3 instances.py restore 19.0 <id>
python3 instances.py reset 19.0         # add --no-apps to leave out your apps, --no-demo for no demo data
python3 instances.py add saas-19.4      # then install it
python3 instances.py archive saas-19.4
python3 instances.py unarchive saas-19.4
python3 instances.py hide saas-20.1     # and: show saas-20.1
python3 instances.py move-to-newer saas-20.1
python3 instances.py check-new          # add saas versions newer than those on the list
python3 instances.py test-apps sale_management,mrp   # the apps of the quick test templates
python3 instances.py test 20.0          # a quick test; prints its address and id
python3 instances.py tests              # the quick tests that run
python3 instances.py test-stop odoo20-test1
```

`install` takes a few minutes and about 2.4 GB of disk space per version. Add `--apps sale,mrp`
to install apps, or `--no-demo` to skip demo data.

## Where things are

- Code: `~/Documents/odoo/versions/<version>/`, one copy per version. The main `odoo` and
  `enterprise` folders are never used or changed.
- Databases: `dashboard_odoo20`, `dashboard_odoo19`, `dashboard_saas_20_1`, and so on. The
  scripts only change databases they created.
- Logs: `.odoo-dashboard/logs/<name>.log`, at the top of this repo.
- Login without a password: the add-on `addons/dashboard_autologin`, loaded by every dashboard
  version but installed in no database.
- Snapshots: `~/Documents/odoo/snapshots/<name>/`. For 19.0 with Sales and
  Manufacturing, one snapshot takes about 17 MB and a few seconds.
- Settings of each version (installed apps, demo data): `.odoo-dashboard/instances.json`, at the
  top of this repo.
- Addresses: `/etc/caddy/odoo-dashboard.caddy`. `instances.py` rewrites it each time it runs, so
  don't edit it by hand.

## Requirements

- The one-time setup in [Run Odoo locally](../../docs/local-odoo-instance.md): PostgreSQL, and
  `odoo` and `enterprise` cloned in `~/Documents/odoo/`.
- `uv` and Caddy, installed by `setup.sh`.
- Linux.

## Tests

The unit tests use a fake Odoo and run in CI:

```bash
python3 test/odoo-dashboard/test_instances.py
python3 test/odoo-dashboard/test_odoo_versions.py
python3 test/odoo-dashboard/test_dashboard.py
```

They use a fake Odoo and a fake PostgreSQL, so they need no network and run in seconds.

The smoke test uses the real Odoo versions on your laptop, and catches what changes between Odoo
versions and in the browser. Run it after changing these scripts, and after adding a version:

```bash
python3 test/odoo-dashboard/smoke_test.py            # changes nothing
python3 test/odoo-dashboard/smoke_test.py --browser  # also clicks through the page (Playwright)
python3 test/odoo-dashboard/smoke_test.py --destructive 19.0  # also Snapshot, Reset and Restore
```
