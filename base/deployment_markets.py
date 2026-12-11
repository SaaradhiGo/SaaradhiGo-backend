"""Which countries this deployment serves (Phase 3, AWS-BOTH-COUNTRIES-PLAN §8).

India and the US run as separate deployments so each country's personal data stays in its region.
`DEPLOYMENT_MARKETS` ("IN", "US" or "IN,US" for QA) names the markets served here. Cities, service
zones, riders, drivers and trips of any other market are refused with the host that serves them.
`check_deployment_markets` fails a deploy whose database already holds another market's rows.
The market directory (`markets.json`) lists every market's hosts and holds no personal data.
"""
import json
import os

from django.conf import settings
from rest_framework import status
from rest_framework.exceptions import APIException

from base.countries import COUNTRIES, country_of_phone

#: Hosts per environment. QA serves both markets from one host; production splits them.
_QA = {'api_base': 'https://api.qa.saaradhigo.com/api/v1/', 'web': 'https://www.qa.saaradhigo.com',
       'admin': 'https://admin.qa.saaradhigo.com'}
DIRECTORIES = {
    'qa': {'IN': _QA, 'US': _QA},
    'production': {
        'IN': {'api_base': 'https://api.saaradhigo.in/api/v1/', 'web': 'https://www.saaradhigo.in',
               'admin': 'https://admin.saaradhigo.in'},
        'US': {'api_base': 'https://api.saaradhigo.com/api/v1/', 'web': 'https://www.saaradhigo.com',
               'admin': 'https://admin.saaradhigo.com'},
    },
}

#: Self-service roles whose account belongs to a market. Staff accounts are not market data.
MARKET_ROLES = ('rider', 'driver')


class MarketNotServed(APIException):
    status_code = status.HTTP_403_FORBIDDEN
    default_code = 'MARKET_NOT_SERVED'

    def __init__(self, code, what='This'):
        self.market = code
        country = COUNTRIES.get(code)
        name = country.name if country else 'that country'
        host = (directory_entry(code) or {}).get('web')
        where = f' It is served at {host}.' if host else ''
        super().__init__(f'{what} belongs to {name}, which this SaaradhiGo service does not serve.{where}')


def parse(value):
    """'IN, us' -> ('IN', 'US'). Unknown codes raise, so a typo fails the start-up, never silently."""
    codes = tuple(dict.fromkeys(c.strip().upper() for c in (value or '').split(',') if c.strip()))
    unknown = [c for c in codes if c not in COUNTRIES]
    if unknown:
        raise ValueError(f'DEPLOYMENT_MARKETS names unknown markets: {", ".join(unknown)}')
    return codes


def explicit():
    """The markets named by DEPLOYMENT_MARKETS; () when unset."""
    return parse(getattr(settings, 'DEPLOYMENT_MARKETS', ''))


def markets():
    """The markets served here. Unset means every supported market (one deployment for all)."""
    return explicit() or tuple(COUNTRIES)


def normalize(code):
    return str(code or '').strip().upper()


def serves(code):
    """Unset serves everything, as before. Set: only the named markets; no code passes."""
    code = normalize(code)
    if not explicit():
        return True
    return bool(code) and code in explicit()


def require(code, what='This'):
    if not serves(code):
        raise MarketNotServed(normalize(code) or None, what)


#: Account placeholders that are not phone numbers (email sign-up, invitations).
PLACEHOLDER_PREFIXES = ('email-', 'inv-')


def require_phone(phone, what='This phone number'):
    """A rider's or driver's number must belong to a served market; an unknown country is refused."""
    if str(phone or '').startswith(PLACEHOLDER_PREFIXES):
        return
    require(phone_market(phone), what)


def environment_name():
    env = str(getattr(settings, 'ENVIRONMENT', '') or '').strip().lower()
    return 'production' if getattr(settings, 'IS_PRODUCTION', False) else env


def directory():
    """{code: {api_base, web, admin}} for every market. MARKETS_DIRECTORY (JSON) overrides it."""
    raw = getattr(settings, 'MARKETS_DIRECTORY', '') or os.environ.get('MARKETS_DIRECTORY', '')
    if raw:
        return validate_directory(raw)
    return DIRECTORIES.get(environment_name(), {})


def validate_directory(raw):
    """Parse MARKETS_DIRECTORY; anything malformed raises ValueError (settings fail the start-up)."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError('MARKETS_DIRECTORY must be an object of markets')
    for code, entry in data.items():
        if code not in COUNTRIES or not isinstance(entry, dict) or {'api_base', 'web', 'admin'} - set(entry):
            raise ValueError(f'MARKETS_DIRECTORY entry {code!r} needs api_base, web and admin')
        if not all(str(entry[k]).startswith('https://') for k in ('api_base', 'web', 'admin')):
            raise ValueError(f'MARKETS_DIRECTORY entry {code!r} must use https')
    return data


def directory_entry(code):
    return directory().get(code)


def markets_document():
    """The public markets.json: every market's name, codes and hosts. No personal data."""
    out = []
    for code, country in COUNTRIES.items():
        hosts = directory_entry(code)
        if not hosts:
            continue
        out.append({'code': code, 'name': country.name, 'calling_code': country.calling_code,
                    'currency': country.currency, 'served_here': serves(code),
                    'api_base': hosts['api_base'], 'web': hosts['web'], 'admin': hosts['admin']})
    return {'version': 1, 'markets': out}


def node_market(path):
    """The market of a GeoNode path such as 'GLOBAL/IN/IN-TG/IN-TG-HYD/' -> 'IN'."""
    parts = [p for p in str(path or '').split('/') if p and p != 'GLOBAL']
    return parts[0] if parts and parts[0] in COUNTRIES else None


def phone_market(phone):
    country = country_of_phone(phone)
    return country.code if country else None
