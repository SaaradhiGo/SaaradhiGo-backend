"""All countries across deployments (Phase 3): each deployment publishes its own markets' totals.

GET command-centre/federation/totals/ is signed with the shared service key (FEDERATION_KEY, HMAC-SHA256
over timestamp, method and path) and answers counts and money totals per market only: no city, person,
trip or place. The console's "All countries" tiles read the other deployments' totals this way; anything
with personal data stays in that country's own console (its `admin` host).
"""
import hashlib
import hmac
import json
import logging
import time
from urllib.parse import urlencode, urlsplit

import requests
from django.conf import settings
from django.core.cache import cache

from base import deployment_markets as dm

logger = logging.getLogger(__name__)

PATH = 'command-centre/federation/totals/'
MAX_SKEW_SECONDS = 300
CACHE_SECONDS = 60
LAST_KNOWN_SECONDS = 7 * 24 * 3600
TIMEOUT_SECONDS = (2, 4)  # connect, read: a down peer costs seconds, then it is cached
#: The only keys a tile may carry across deployments: counts and money totals.
TILE_KEYS = ('code', 'name', 'currency', 'requests', 'completed', 'completion_rate', 'sos_open',
             'payouts_waiting', 'payouts_waiting_minor', 'revenue_minor', 'live_cities')


def keys():
    """The service keys, newest first; the first signs, any verifies (rotation)."""
    return [k.strip() for k in str(getattr(settings, 'FEDERATION_KEY', '') or '').split(',') if k.strip()]


def signature(key, timestamp, method, path_qs):
    message = f'{timestamp}\n{method.upper()}\n{path_qs}'.encode()
    return hmac.new(key.encode(), message, hashlib.sha256).hexdigest()


def verify(request, now=None):
    """True when the request carries a fresh signature made with one of our keys."""
    ts, sig = request.headers.get('X-SG-Timestamp', ''), request.headers.get('X-SG-Signature', '')
    if not (ts.isdigit() and sig and keys()):
        return False
    if abs((now or time.time()) - int(ts)) > MAX_SKEW_SECONDS:
        return False
    path_qs = request.get_full_path()
    return any(hmac.compare_digest(signature(k, ts, request.method, path_qs), sig) for k in keys())


def clean_tile(tile):
    return {k: tile.get(k) for k in TILE_KEYS}


def local_totals(date_range=None, now=None):
    """Tiles for the markets served here, over every city, with money."""
    from servers.admin_access.models import CITY, GeoNode

    from .today import country_tiles

    cities = [c for c in GeoNode.objects.filter(kind=CITY).order_by('path')
              if dm.serves(dm.node_market(c.path))]
    return [clean_tile(t) for t in country_tiles(cities, now=now, date_range=date_range, money=True)]


def _fetch(code, entry, date_range):
    query = urlencode({'date_from': date_range[0].isoformat(), 'date_to': date_range[1].isoformat()}) if date_range else ''
    url = entry['api_base'].rstrip('/') + '/' + PATH + (f'?{query}' if query else '')
    parts = urlsplit(url)
    path_qs = parts.path + (f'?{parts.query}' if parts.query else '')
    ts = str(int(time.time()))
    response = requests.get(url, timeout=TIMEOUT_SECONDS, allow_redirects=False, headers={
        'X-SG-Timestamp': ts, 'X-SG-Signature': signature(keys()[0], ts, 'GET', path_qs)})
    response.raise_for_status()
    tiles = (response.json() or {}).get('markets') or []
    return next((clean_tile(t) for t in tiles if t.get('code') == code), None)


def remote_tiles(money, date_range=None):
    """Tiles of every market this deployment does NOT serve, read from its own deployment.

    Each carries `remote: True` and its console's `admin` host. Unreachable means `unavailable`, never
    a zero. Money is left out (None) for a caller without finance.read."""
    from base.countries import COUNTRIES

    out = []
    for code, country in COUNTRIES.items():
        entry = dm.directory_entry(code)
        if dm.serves(code) or not entry:
            continue
        tile = None
        if keys():
            key = 'federation:' + hashlib.sha256(json.dumps([code, entry['api_base'], str(date_range)]).encode()).hexdigest()[:24]
            tile = cache.get(key)
            if tile is None:
                try:
                    tile = _fetch(code, entry, date_range)
                except (requests.RequestException, ValueError):
                    logger.warning('federation: totals for %s unavailable', code)
                # A down peer is remembered too, so each page load does not wait on it again.
                cache.set(key, tile or {}, CACHE_SECONDS)
            tile = tile or None
        base = {'code': code, 'name': country.name, 'currency': country.currency,
                'remote': True, 'admin': entry['admin']}
        last_key = f'federation:live_cities:{code}'
        if tile is None:
            # Its last known live cities decide whether an unreachable country counts as launched.
            out.append({**base, 'unavailable': True, 'live_cities': cache.get(last_key)})
            continue
        cache.set(last_key, tile.get('live_cities') or 0, LAST_KNOWN_SECONDS)
        tile = {**tile, **base, 'unavailable': False}
        if not money:
            tile['revenue_minor'] = tile['payouts_waiting_minor'] = None
            tile['payouts_waiting'] = 0  # as a local tile without finance.read
        out.append(tile)
    return out
