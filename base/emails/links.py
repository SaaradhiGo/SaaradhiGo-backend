"""Links in emails point at the recipient's market host (base/deployment_markets.py): India
www/admin.saaradhigo.in, US www/admin.saaradhigo.com, QA www/admin.qa.saaradhigo.com for both.
With no directory for this environment (local, tests) the public link falls back to FRONTEND_URL."""

from django.conf import settings


def _host(market, kind):
    from base.deployment_markets import directory_entry

    entry = directory_entry(str(market or '').upper()) or {}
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
