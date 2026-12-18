{
    'name': 'Dashboard autologin',
    'summary': 'Lets the Odoo dashboard open this database already logged in as admin',
    'description': """
Loaded as a server-wide module (--load) by scripts/odoo-dashboard/instances.py, never installed in
a database. /dashboard/login?token=... logs the browser in as the admin user, but only with the
secret token that instances.py writes in the database each time it starts Odoo.
""",
    'depends': ['web'],
    'author': 'odoo-writer-setup',
    'license': 'LGPL-3',
    'installable': True,
}
