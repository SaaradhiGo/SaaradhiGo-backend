"""Links in emails point at the recipient's market host (base/deployment_markets.py): India
www/admin.saaradhigo.com, US www/admin.us.saaradhigo.com, QA www/admin.qa.saaradhigo.com for both.
A single-market deployment (DEPLOY_MARKET, or one DEPLOYMENT_MARKETS) always links to its own host:
its tokens exist only in its database. With no directory (local, tests) links use FRONTEND_URL."""

from django.conf import settings


def link_market(market):
    """The deployment's own market when it serves one, else the recipient's."""
    from base.deployment_markets import explicit

    served = explicit()
    own = served[0] if len(served) == 1 else str(getattr(settings, 'DEPLOY_MARKET', '') or '').upper()
    return own or str(market or '').upper()


def _host(market, kind):
    from base.deployment_markets import directory_entry

    entry = directory_entry(link_market(market)) or {}
    if entry.get(kind):
        return entry[kind].rstrip('/')
    return (getattr(settings, 'FRONTEND_URL', '') or '').rstrip('/')


def web_link(market, path):
    """A public page (set password, verify email) on the market's www host; '' if none is known."""
    base = _host(market, 'web')
    return f'{base}{path}' if base else ''


def console_link(market, path):
    """A console page (`/ops/...`) on the market's admin host; '' if none is known."""
    base = _host(market, 'admin')
    return f'{base}/ops{path}' if base else ''
