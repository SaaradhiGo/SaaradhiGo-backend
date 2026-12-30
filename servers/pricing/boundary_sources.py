"""Where a city's or a place's real boundary comes from (round 18, service areas).

* USA, cities: US Census TIGERweb, layer "Incorporated Places" (public domain).
* India, cities, and special places (airports, stations, bus stands) in both countries:
  OpenStreetMap through Nominatim (search, lookup) and Overpass (nearby towns). OSM data is
  ODbL: the console shows `OSM_CREDIT` wherever it draws one of these shapes.
* Never GADM: its licence forbids commercial use.

Every function here talks to the network and returns plain dicts; the caching (one fetch per
place, ever) is in `service_areas.boundary`. Nominatim's usage policy allows at most one request
a second with an identifying User-Agent: `_nominatim` spaces the calls through the cache.
Nothing personal is ever sent: only place names a staff member typed and coordinates of places.
"""
import logging
import time

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

TIGER_PLACES = ('https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/'
                'Places_CouSub_ConCity_SubMCD/MapServer/4')
NOMINATIM = 'https://nominatim.openstreetmap.org'
OVERPASS = 'https://overpass-api.de/api/interpreter'
TIGER_CREDIT = 'Boundaries: US Census TIGER/Line (public domain)'
OSM_CREDIT = '© OpenStreetMap contributors (ODbL)'
TIMEOUT = 20
#: Simplification passed to the sources, in degrees (about 50 m): enough for a service area.
SIMPLIFY_DEG = 0.0005

#: US state postal code -> FIPS code (TIGER's STATE field).
US_FIPS = {
    'AL': '01', 'AK': '02', 'AZ': '04', 'AR': '05', 'CA': '06', 'CO': '08', 'CT': '09', 'DE': '10',
    'DC': '11', 'FL': '12', 'GA': '13', 'HI': '15', 'ID': '16', 'IL': '17', 'IN': '18', 'IA': '19',
    'KS': '20', 'KY': '21', 'LA': '22', 'ME': '23', 'MD': '24', 'MA': '25', 'MI': '26', 'MN': '27',
    'MS': '28', 'MO': '29', 'MT': '30', 'NE': '31', 'NV': '32', 'NH': '33', 'NJ': '34', 'NM': '35',
    'NY': '36', 'NC': '37', 'ND': '38', 'OH': '39', 'OK': '40', 'OR': '41', 'PA': '42', 'RI': '44',
    'SC': '45', 'SD': '46', 'TN': '47', 'TX': '48', 'UT': '49', 'VT': '50', 'VA': '51', 'WA': '53',
    'WV': '54', 'WI': '55', 'WY': '56',
}

#: What OSM calls each kind of special place.
PLACE_KINDS = {
    'airport': {'q': 'airport', 'match': {('aeroway', 'aerodrome')}},
    'railway_station': {'q': 'railway station', 'match': {('railway', 'station'), ('public_transport', 'station'),
                                                           ('building', 'train_station')}},
    'bus_stand': {'q': 'bus station', 'match': {('amenity', 'bus_station'), ('public_transport', 'station'),
                                                ('highway', 'bus_stop')}},
}
#: Nominatim address types that are a city, a town or similar.
SETTLEMENT_TYPES = {'city', 'town', 'municipality', 'village', 'suburb', 'city_district', 'borough'}


class SourceError(Exception):
    """The boundary source did not answer usefully. `str()` is safe to show staff."""


def _user_agent():
    return getattr(settings, 'BOUNDARY_LOOKUP_USER_AGENT',
                   'SaaradhiGo-backend/1.0 (+https://saaradhigo.com)')


def _get(url, params, *, what):
    try:
        r = requests.get(url, params=params, timeout=TIMEOUT, headers={'User-Agent': _user_agent()})
    except requests.RequestException as exc:
        logger.warning('boundary source %s failed: %s', what, exc.__class__.__name__)
        raise SourceError(f'The {what} lookup did not answer. Try again in a minute.') from exc
    if r.status_code != 200:
        logger.warning('boundary source %s answered %s', what, r.status_code)
        raise SourceError(f'The {what} lookup answered {r.status_code}. Try again in a minute.')
    try:
        return r.json()
    except ValueError as exc:
        raise SourceError(f'The {what} lookup sent something unreadable.') from exc


def _nominatim(path, params):
    # One request a second across every worker (Nominatim usage policy).
    for _ in range(20):
        if cache.add('boundary:nominatim:slot', 1, timeout=1):
            break
        time.sleep(0.1)
    return _get(f'{NOMINATIM}/{path}', {**params, 'format': 'jsonv2'}, what='OpenStreetMap')


def _centre(lat, lng):
    return {'lat': round(float(lat), 6), 'lng': round(float(lng), 6)}


# ---------------------------------------------------------------------------
# USA: TIGER
# ---------------------------------------------------------------------------

def _tiger_city(attrs, state):
    name = str(attrs.get('NAME') or '')
    for suffix in (' city', ' town', ' village', ' borough', ' municipality'):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return {'ref': f"tiger:{attrs['GEOID']}", 'name': name, 'kind': 'city',
            'detail': f'City · {state}', 'centre': _centre(attrs['CENTLAT'], attrs['CENTLON'])}


def tiger_search(state_code, q, state_name):
    fips = US_FIPS.get(state_code)
    if not fips:
        return []
    safe = ''.join(ch for ch in q if ch.isalnum() or ch in " .-'").replace("'", "''")
    data = _get(f'{TIGER_PLACES}/query', {
        'where': f"STATE='{fips}' AND UPPER(BASENAME) LIKE UPPER('{safe}%')",
        'outFields': 'NAME,GEOID,CENTLAT,CENTLON,AREALAND', 'returnGeometry': 'false',
        'orderByFields': 'AREALAND DESC', 'resultRecordCount': 15, 'f': 'json'}, what='Census')
    return [_tiger_city(f['attributes'], state_name) for f in data.get('features', [])]


def tiger_nearby(lat, lng, state_name, radius_km=40):
    data = _get(f'{TIGER_PLACES}/query', {
        'geometry': f'{lng},{lat}', 'geometryType': 'esriGeometryPoint', 'inSR': 4326,
        'spatialRel': 'esriSpatialRelIntersects', 'distance': radius_km,
        'units': 'esriSRUnit_Kilometer', 'outFields': 'NAME,GEOID,CENTLAT,CENTLON',
        'returnGeometry': 'false', 'resultRecordCount': 40, 'f': 'json'}, what='Census')
    return [_tiger_city(f['attributes'], state_name) for f in data.get('features', [])]


def tiger_boundary(geoid):
    data = _get(f'{TIGER_PLACES}/query', {
        'where': f"GEOID='{''.join(ch for ch in geoid if ch.isdigit())}'",
        'outFields': 'NAME,GEOID,CENTLAT,CENTLON', 'returnGeometry': 'true', 'outSR': 4326,
        'maxAllowableOffset': SIMPLIFY_DEG, 'f': 'geojson'}, what='Census')
    feats = data.get('features') or []
    if not feats:
        raise SourceError('The Census has no boundary for that place.')
    props = feats[0].get('properties') or {}
    city = _tiger_city(props, '')
    return {'name': city['name'], 'source': 'tiger', 'credit': TIGER_CREDIT,
            'geometry': feats[0]['geometry'], 'centre': city['centre']}


# ---------------------------------------------------------------------------
# OpenStreetMap: Nominatim and Overpass
# ---------------------------------------------------------------------------

def _osm_ref(row):
    return f"osm:{str(row['osm_type'])[0].upper()}{row['osm_id']}"


def osm_city_search(country, state_name, q):
    rows = _nominatim('search', {'q': f'{q}, {state_name}', 'countrycodes': country.lower(),
                                 'addressdetails': 1, 'limit': 15, 'dedupe': 1})
    out = []
    for row in rows:
        kind = row.get('addresstype') or row.get('type')
        if kind not in SETTLEMENT_TYPES:
            continue
        if state_name and (row.get('address') or {}).get('state') not in (None, state_name):
            continue
        out.append({'ref': _osm_ref(row), 'name': row.get('name') or q, 'kind': kind,
                    'detail': f"{kind.replace('_', ' ').capitalize()} · {state_name}",
                    'centre': _centre(row['lat'], row['lon'])})
    return out


def osm_nearby(lat, lng, state_name, radius_km=40):
    query = (f'[out:json][timeout:25];relation["boundary"="administrative"]["name"]'
             f'["admin_level"~"^(7|8|9)$"](around:{int(radius_km * 1000)},{lat},{lng});out center tags 60;')
    data = _get(OVERPASS, {'data': query}, what='OpenStreetMap')
    out = []
    for el in data.get('elements', []):
        c = el.get('center') or {}
        tags = el.get('tags') or {}
        if 'lat' not in c:
            continue
        out.append({'ref': f"osm:R{el['id']}", 'name': tags.get('name:en') or tags.get('name'),
                    'kind': 'city', 'detail': f'Town · {state_name}', 'centre': _centre(c['lat'], c['lon'])})
    return out


def osm_boundary(ref):
    osm_id = ref.split(':', 1)[1]
    rows = _nominatim('lookup', {'osm_ids': osm_id, 'polygon_geojson': 1,
                                 'polygon_threshold': SIMPLIFY_DEG})
    if not rows:
        raise SourceError('OpenStreetMap has no boundary for that place.')
    row = rows[0]
    geometry = row.get('geojson') or {}
    if geometry.get('type') not in ('Polygon', 'MultiPolygon'):
        geometry = None  # a point or a line: the caller offers a circle instead
    return {'name': row.get('name') or row.get('display_name', '').split(',')[0],
            'source': 'osm', 'credit': OSM_CREDIT, 'geometry': geometry,
            'centre': _centre(row['lat'], row['lon']),
            'category': (row.get('category'), row.get('type'))}


def osm_places(kind, q, box):
    """Places of `kind` inside `box` (west, south, east, north)."""
    spec = PLACE_KINDS[kind]
    west, south, east, north = box
    rows = _nominatim('search', {'q': q or spec['q'], 'viewbox': f'{west},{north},{east},{south}',
                                 'bounded': 1, 'limit': 15, 'polygon_geojson': 0})
    matching = [r for r in rows if (r.get('category'), r.get('type')) in spec['match']]
    # A typed search may name the terminal building rather than the tagged station: then keep
    # what it found rather than nothing.
    out = []
    for row in (matching or (rows if q else [])):
        out.append({'ref': _osm_ref(row), 'name': row.get('name') or row['display_name'].split(',')[0],
                    'kind': kind, 'detail': ', '.join(row.get('display_name', '').split(', ')[1:3]),
                    'centre': _centre(row['lat'], row['lon']),
                    'has_boundary': row.get('osm_type') in ('way', 'relation')})
    return out
