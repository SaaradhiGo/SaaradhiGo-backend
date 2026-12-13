"""The email colours and font (product standard, 17 Nov 2026). The frame itself is
templates/emails/base.html: black band with the wordmark, white card, one gold button, 14px notes."""

INK = '#121212'
TEXT_2 = '#4A4A4A'
TEXT_3 = '#6B6B6B'
BAND = '#F6F6F6'
LINE = '#E4E4E4'
GOLD = '#F5A623'
GOLD_LIGHT = '#F5C451'
FONT = "Inter, -apple-system, 'Segoe UI', Roboto, Arial, sans-serif"



def logo_url(market):
    """The header logo for a market: EMAIL_LOGO_URL (a URL, or JSON per market), else the market's www
    host + /brand/email-logo.png, else '' (the header then shows the wordmark as text)."""
    import json

    from django.conf import settings

    raw = (getattr(settings, 'EMAIL_LOGO_URL', '') or '').strip()
    if raw.startswith('{'):
        try:
            return str(json.loads(raw).get(market) or '')
        except ValueError:
            return ''
    if raw:
        return raw
    from base.deployment_markets import directory_entry

    web = (directory_entry(market) or {}).get('web', '')
    return f'{web}/brand/email-logo.png' if web else ''
