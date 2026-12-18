import hmac

from odoo import http
from odoo.http import request

TOKEN_KEY = 'odoo_dashboard.login_token'


def finalize(session, env):
    """Turn the pre-login into a login. A Session method up to 19.0, a function from 20.0."""
    if hasattr(session, 'finalize'):
        session.finalize(env)
    else:
        from odoo.http.session import finalize as finalize_session  # noqa: PLC0415
        finalize_session(session, env)


class DashboardLogin(http.Controller):

    @http.route('/dashboard/login', type='http', auth='public', methods=['GET'], sitemap=False)
    def dashboard_login(self, token='', **kwargs):
        params = request.env['ir.config_parameter'].sudo()
        # get_str from 20.0, get_param before
        expected = (params.get_str(TOKEN_KEY) if hasattr(params, 'get_str') else params.get_param(TOKEN_KEY)) or ''
        if not expected or not hmac.compare_digest(token.encode(), expected.encode()):
            return request.redirect('/web/login')
        admin = request.env.ref('base.user_admin').sudo()
        session = request.session
        session['pre_login'] = admin.login
        session['pre_uid'] = admin.id
        finalize(session, request.env)
        return request.redirect('/odoo')
