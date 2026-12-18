import hmac

from odoo import http
from odoo.http import request

TOKEN_KEY = 'odoo_dashboard.login_token'
# The users the dashboard can open Odoo as: name -> XML id. light exists from 20.0.
USERS = {
    'admin': 'base.user_admin',
    'demo': 'base.user_demo',
    'light': 'base.user_light',
    'portal': 'base.demo_user0',
}


def finalize(session, env):
    """Turn the pre-login into a login. A Session method up to 19.0, a function from 20.0."""
    if hasattr(session, 'finalize'):
        session.finalize(env)
    else:
        from odoo.http.session import finalize as finalize_session  # noqa: PLC0415
        finalize_session(session, env)


class DashboardLogin(http.Controller):

    @http.route('/dashboard/login', type='http', auth='public', methods=['GET'], sitemap=False)
    def dashboard_login(self, token='', user='admin', **kwargs):
        params = request.env['ir.config_parameter'].sudo()
        # get_str from 20.0, get_param before
        expected = (params.get_str(TOKEN_KEY) if hasattr(params, 'get_str') else params.get_param(TOKEN_KEY)) or ''
        if not expected or not hmac.compare_digest(token.encode(), expected.encode()):
            return request.redirect('/web/login')
        target = USERS.get(user) and request.env.ref(USERS[user], raise_if_not_found=False)
        if not target or not target.sudo().active:
            return request.redirect('/web/login')
        target = target.sudo()
        session = request.session
        session['pre_login'] = target.login
        session['pre_uid'] = target.id
        finalize(session, request.env)
        if not target.share:
            return request.redirect('/odoo')
        portal = request.env['ir.module.module'].sudo().search_count([('name', '=', 'portal'), ('state', '=', 'installed')])
        return request.redirect('/my' if portal else '/web/login_successful')
