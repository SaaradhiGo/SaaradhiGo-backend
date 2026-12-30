"""Service areas (round 18): staff pick country -> state -> city; everything else is worked out.

The console's "Service areas" flow is a thin layer over the zone model and its maker-checker
(`zone_workflow`), which stay the authority: nothing here writes a zone. This module

* looks boundaries up (`boundary_sources`) and keeps each one in `BoundaryCache`, so a place is
  fetched once;
* merges several cities into one area, fills the small gaps between them and drops holes;
* works out the code, name, currency, timezone, distance unit, tax mode, parent and priority;
* for a special area (airport, railway station, bus stand) inside a city, finds the city it
  sits in, and when the place falls outside it, proposes the city's extended boundary, applied
  in the SAME approval as the special area (`zone_workflow.propose_create(extend_parent=...)`);
* raises the request through `zone_workflow.propose_create`, so the checks, the impact preview
  and the approval are the ones every zone change already gets.

Existing zones are never touched by any of this unless a maker extends one on purpose.
"""
import math
import re

from django.core.cache import cache
from shapely import concave_hull
from shapely.geometry import MultiPolygon, Polygon, shape
from shapely.ops import nearest_points, unary_union

from base.countries import get_country
from base.regions import IN_STATES, US_STATES
from servers.admin_access.models import GeoNode
from servers.approvals.service import InvalidRequest

from . import boundary_sources as src
from . import zone_geometry as geo
from .boundary_models import BoundaryCache
from .models import ServiceZone
from .services import _polygon_for_zone

#: Priorities: a smaller area wins over a larger one it sits inside.
PRIORITY = {'city': 10, 'subzone': 100}
#: Gaps narrower than this (degrees, about 1 km) between merged cities are filled.
GAP_DEG = 0.01
#: How tightly separate cities are wrapped into one area (0 = tightest, 1 = convex hull).
HULL_RATIO = 0.3
#: The most points an area is drawn with: enough for a city edge, few enough to drag.
MAX_VERTICES = 250
SPECIAL_KINDS = {
    'airport': {'suffix': 'AIRPORT', 'word': 'airport', 'label': 'Airport'},
    'railway_station': {'suffix': 'RAIL', 'word': 'railway station', 'label': 'Railway station'},
    'bus_stand': {'suffix': 'BUS', 'word': 'bus stand', 'label': 'Bus stand'},
}
#: Search radius around a city for its special places (an airport is often outside the city).
PLACE_SEARCH_KM = 40
NEARBY_KM = 40
SEARCH_CACHE_SECONDS = 24 * 3600

#: A US state's timezone; states split between zones get their main one, with the exceptions
#: that matter in `_us_timezone`. India is one zone (Asia/Kolkata).
US_TZ = {
    **dict.fromkeys(['CT', 'DE', 'DC', 'FL', 'GA', 'IN', 'ME', 'MD', 'MA', 'MI', 'NH', 'NJ', 'NY', 'NC',
                     'OH', 'PA', 'RI', 'SC', 'VT', 'VA', 'WV', 'KY'], 'America/New_York'),
    **dict.fromkeys(['AL', 'AR', 'IL', 'IA', 'KS', 'LA', 'MN', 'MS', 'MO', 'NE', 'ND', 'OK', 'SD', 'TN',
                     'TX', 'WI'], 'America/Chicago'),
    **dict.fromkeys(['CO', 'MT', 'NM', 'UT', 'WY'], 'America/Denver'),
    'ID': 'America/Boise', 'AZ': 'America/Phoenix',
    **dict.fromkeys(['CA', 'NV', 'OR', 'WA'], 'America/Los_Angeles'),
    'AK': 'America/Anchorage', 'HI': 'Pacific/Honolulu',
}


# ---------------------------------------------------------------------------
# States, timezones, codes
# ---------------------------------------------------------------------------

def state_names(country):
    if country == 'IN':
        return {code: name for code, (name, _pins) in IN_STATES.items()}
    if country == 'US':
        return dict(US_STATES)
    raise InvalidRequest('country must be IN or US.', code='UNKNOWN_COUNTRY', field='country')


def states(country):
    names = state_names(country)
    counts = {}
    for code in ServiceZone.objects.filter(country=country, is_active=True,
                                           zone_type='city').values_list('state_code', flat=True):
        counts[code] = counts.get(code, 0) + 1
    rows = [{'code': c, 'name': n, 'areas': counts.get(c, 0)} for c, n in names.items()]
    return sorted(rows, key=lambda r: r['name'])


def state_name(country, state):
    name = state_names(country).get(str(state or '').upper())
    if not name:
        raise InvalidRequest(f'Unknown state {state!r} for {country}.', code='UNKNOWN_STATE',
                             field='state')
    return name


def timezone_for(country, state, lat=None):
    if country == 'IN':
        return 'Asia/Kolkata'
    if state == 'ID' and lat is not None and lat > 45.5:
        return 'America/Los_Angeles'  # the Idaho panhandle keeps Pacific time
    return US_TZ.get(state, get_country(country).default_timezone)


def _letters(name):
    words = [w for w in re.split(r'[^A-Za-z]+', name.upper()) if w]
    if not words:
        return 'XXX'
    if len(words) == 1:
        return (words[0] + 'XX')[:3]
    return (words[0][:2] + words[1][:1])


def city_code(country, state, name):
    base = f'{country}-{state}-'
    first = _letters(name)
    word = re.sub(r'[^A-Z]', '', name.upper()) or 'XXX'
    for candidate in [first, word[:3], word[:2] + word[-1:], *(f'{word[:2]}{n}' for n in range(2, 10))]:
        code = base + candidate
        if not ServiceZone.objects.filter(code=code).exists():
            return code
    raise InvalidRequest('Could not find a free code; set one under Advanced.', code='CODE_TAKEN',
                         field='code')


def special_code(parent_code, kind):
    base = f"{parent_code}-{SPECIAL_KINDS[kind]['suffix']}"
    for code in [base, *(f'{base}{n}' for n in range(2, 10))]:
        if not ServiceZone.objects.filter(code=code).exists():
            return code
    raise InvalidRequest('Could not find a free code; set one under Advanced.', code='CODE_TAKEN',
                         field='code')


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------

def _round(geom):
    def ring(coords):
        return [[round(x, 6), round(y, 6)] for x, y in coords]

    def poly(p):
        return [ring(p.exterior.coords)] + [ring(i.coords) for i in p.interiors]

    if isinstance(geom, MultiPolygon):
        return {'type': 'MultiPolygon', 'coordinates': [poly(p) for p in geom.geoms]}
    return {'type': 'Polygon', 'coordinates': poly(geom)}


def vertex_count(geom):
    parts = geom.geoms if isinstance(geom, MultiPolygon) else [geom]
    return sum(len(p.exterior.coords) - 1 for p in parts)


def _no_holes(geom):
    parts = geom.geoms if isinstance(geom, MultiPolygon) else [geom]
    kept = [Polygon(p.exterior) for p in parts if not p.is_empty]
    return kept[0] if len(kept) == 1 else MultiPolygon(kept)


def tidy(geom, *, max_vertices=MAX_VERTICES):
    """Valid, hole-free, simplified to at most `max_vertices` points."""
    geom = geom.buffer(0)
    if geom.geom_type == 'GeometryCollection':
        geom = unary_union([g for g in geom.geoms if g.geom_type in ('Polygon', 'MultiPolygon')])
    geom = _no_holes(geom)
    tolerance = 0.0002
    simple = geom
    while vertex_count(simple) > max_vertices and tolerance < 0.05:
        simple = _no_holes(geom.simplify(tolerance, preserve_topology=True).buffer(0))
        tolerance *= 1.6
    return simple


def merge(geoms):
    """One area from several city boundaries: joined, small gaps filled, holes dropped.

    Cities that still do not touch (Filer is 10 km from Twin Falls) are joined by a tight
    outline around them (a concave hull), so the area is one shape that also covers the roads
    between them, as the console shows. The maker can still drag the edge in."""
    joined = unary_union([g.buffer(0) for g in geoms])
    closed = unary_union([joined, joined.buffer(GAP_DEG, join_style=2).buffer(-GAP_DEG, join_style=2)])
    if isinstance(closed, MultiPolygon):
        closed = unary_union([closed, concave_hull(closed, ratio=HULL_RATIO)])
    return tidy(closed)


def circle(lat, lng, radius_m, points=48):
    dlat = radius_m / 1000 / geo.KM_PER_DEG_LAT
    dlng = radius_m / 1000 / (geo.KM_PER_DEG_LON_EQUATOR * math.cos(math.radians(lat)))
    return Polygon([(lng + dlng * math.cos(2 * math.pi * i / points),
                     lat + dlat * math.sin(2 * math.pi * i / points)) for i in range(points)])


def extended(parent_geom, place_geom):
    """`parent_geom` grown to take in `place_geom` and the ground between them."""
    margin = place_geom.buffer(GAP_DEG / 2)
    near_parent, _near_place = nearest_points(parent_geom, margin)
    bridge = unary_union([margin, near_parent.buffer(GAP_DEG)]).convex_hull
    return tidy(unary_union([parent_geom, margin, bridge]), max_vertices=MAX_VERTICES * 2)


def _edited(raw):
    if not raw:
        return None
    try:
        cleaned = geo.normalise(raw)
        return shape(cleaned).buffer(0)
    except (geo.GeometryError, ValueError, TypeError, KeyError) as exc:
        raise InvalidRequest(f'The edited boundary is not a polygon: {exc}', code='POLYGON_INVALID',
                             field='geometry')


# ---------------------------------------------------------------------------
# Lookups (cached)
# ---------------------------------------------------------------------------

def _ref(raw):
    ref = str(raw or '').strip()
    if not re.match(r'^(tiger:\d{5,10}|osm:[NWR]\d{1,12})$', ref):
        raise InvalidRequest('That place reference is not one this server gave out.',
                             code='INVALID_REF', field='ref')
    return ref


def _source_call(fn, *args):
    try:
        return fn(*args)
    except src.SourceError as exc:
        raise InvalidRequest(str(exc), code='BOUNDARY_SOURCE_UNAVAILABLE', field='ref')


def boundary(raw_ref):
    ref = _ref(raw_ref)
    row = BoundaryCache.objects.filter(ref=ref).first()
    if row is None:
        got = _source_call(src.tiger_boundary, ref.split(':')[1]) if ref.startswith('tiger:') \
            else _source_call(src.osm_boundary, ref)
        geometry = got['geometry']
        if geometry is not None:
            geometry = _round(tidy(shape(geometry), max_vertices=MAX_VERTICES * 4))
        row, _ = BoundaryCache.objects.update_or_create(ref=ref, defaults={
            'name': (got['name'] or ref)[:160], 'source': got['source'], 'credit': got['credit'],
            'geometry': geometry, 'centre_lat': got['centre']['lat'],
            'centre_lng': got['centre']['lng'], 'category': list(got.get('category') or [])})
    out = row.as_dict()
    out['area_km2'] = round(geo.area_km2(shape(row.geometry)), 3) if row.geometry else None
    return out


def _covered_by(lat, lng):
    from .services import zones_containing_point

    for zone in zones_containing_point(lat, lng):
        while zone.parent_id and zone.zone_type != 'city':
            zone = zone.parent
        return {'id': zone.id, 'code': zone.code, 'name': zone.name}
    return None


def _cached(key, fn):
    hit = cache.get(key)
    if hit is None:
        hit = fn()
        cache.set(key, hit, SEARCH_CACHE_SECONDS)
    return hit


def search_cities(country, state, q):
    q = str(q or '').strip()
    if len(q) < 2:
        return {'credit': '', 'cities': []}
    name = state_name(country, state)
    key = f'svcarea:cities:{country}:{state}:{q.lower()}'
    if country == 'US':
        rows = _cached(key, lambda: _source_call(src.tiger_search, state, q, name))
        credit = src.TIGER_CREDIT
    else:
        rows = _cached(key, lambda: _source_call(src.osm_city_search, country, name, q))
        credit = src.OSM_CREDIT
    return {'credit': credit, 'cities': [
        {**r, 'covered_by': _covered_by(r['centre']['lat'], r['centre']['lng'])} for r in rows]}


def _km(a, b):
    dy = (a['lat'] - b['lat']) * geo.KM_PER_DEG_LAT
    dx = (a['lng'] - b['lng']) * geo.KM_PER_DEG_LON_EQUATOR * math.cos(math.radians(a['lat']))
    return math.hypot(dx, dy)


def nearby(raw_ref, exclude=()):
    ref = _ref(raw_ref)
    here = boundary(ref)
    centre = here['centre']
    skip = {ref, *exclude}
    key = f'svcarea:nearby:{ref}'
    if ref.startswith('tiger:'):
        rows = _cached(key, lambda: _source_call(src.tiger_nearby, centre['lat'], centre['lng'], '', NEARBY_KM))
        credit = src.TIGER_CREDIT
    else:
        rows = _cached(key, lambda: _source_call(src.osm_nearby, centre['lat'], centre['lng'], '', NEARBY_KM))
        credit = src.OSM_CREDIT
    out = []
    for r in rows:
        if r['ref'] in skip or not r.get('name'):
            continue
        if _covered_by(r['centre']['lat'], r['centre']['lng']) is not None:
            continue
        out.append({**r, 'distance_km': round(_km(centre, r['centre']), 1), 'covered_by': None})
    out.sort(key=lambda r: r['distance_km'])
    return {'credit': credit, 'cities': out[:12]}


def _zone(zone_id):
    try:
        zone = ServiceZone.objects.select_related('geo_node', 'parent').get(pk=int(zone_id))
    except (ServiceZone.DoesNotExist, TypeError, ValueError):
        raise InvalidRequest('No such service area.', code='ZONE_NOT_FOUND', field='zone')
    return zone


def places(zone_id, kind, q=''):
    if kind not in SPECIAL_KINDS:
        raise InvalidRequest(f'kind must be one of {sorted(SPECIAL_KINDS)}.', code='INVALID_KIND',
                             field='kind')
    zone = _zone(zone_id)
    geom = _polygon_for_zone(zone)
    west, south, east, north = geom.bounds
    pad_lat = PLACE_SEARCH_KM / geo.KM_PER_DEG_LAT
    pad_lng = PLACE_SEARCH_KM / (geo.KM_PER_DEG_LON_EQUATOR * math.cos(math.radians((south + north) / 2)))
    box = (west - pad_lng, south - pad_lat, east + pad_lng, north + pad_lat)
    q = str(q or '').strip()[:80]
    key = f'svcarea:places:{zone.id}:{kind}:{q.lower()}'
    rows = _cached(key, lambda: _source_call(src.osm_places, kind, q, tuple(round(b, 4) for b in box)))
    return {'credit': src.OSM_CREDIT, 'places': rows}


# ---------------------------------------------------------------------------
# Drafts: everything worked out, nothing saved
# ---------------------------------------------------------------------------

def _problems(values, geom, *, zone=None, parent_geom=None):
    from .zone_workflow import check_world

    out = []
    try:
        geo.validate(_round(geom))
    except geo.GeometryError as exc:
        out.append({'code': exc.code, 'message': exc.message})
        return out
    try:
        check_world(values, geom, zone, parent_geom=parent_geom)
    except InvalidRequest as exc:
        out.append({'code': getattr(exc, 'code', 'INVALID'), 'message': str(getattr(exc, 'message', exc))})
    return out


def _market(country, state, lat):
    profile = get_country(country)
    return {'currency': profile.currency, 'timezone_name': timezone_for(country, state, lat),
            'distance_unit': profile.distance_unit, 'tax_mode': profile.tax_mode}


def draft_city(data):
    country = str(data.get('country') or '').upper()
    state = str(data.get('state') or '').upper()
    sname = state_name(country, state)
    refs = data.get('refs') or []
    if not isinstance(refs, list) or not refs:
        raise InvalidRequest('Pick at least one city.', code='FIELD_REQUIRED', field='refs')
    if len(refs) > 12:
        raise InvalidRequest('At most 12 cities in one area.', code='TOO_MANY', field='refs')
    cities = [boundary(r) for r in refs]
    missing = [c['name'] for c in cities if not c['geometry']]
    if missing:
        raise InvalidRequest(f'No boundary is published for {", ".join(missing)}.',
                             code='NO_BOUNDARY', field='refs')
    official = merge([shape(c['geometry']) for c in cities])
    edited = _edited(data.get('geometry'))
    geom = tidy(edited) if edited is not None else official
    first = cities[0]['name']
    name = first if len(cities) == 1 else f'{first} area'
    code = city_code(country, state, first)
    node = GeoNode.objects.filter(code=code, kind='city').first()
    values = {
        'code': code, 'name': name, 'country': country, 'state_code': state, 'city': first[:64],
        'zone_type': 'city', 'parent': None, 'priority': PRIORITY['city'],
        **_market(country, state, cities[0]['centre']['lat']),
        'geo_node': code, 'is_active': True,
        'metadata': {'boundary_refs': [c['ref'] for c in cities], 'cities': [c['name'] for c in cities],
                     'boundary_credit': cities[0]['credit'], 'edited': edited is not None},
    }
    return {
        'values': values, 'geometry': _round(geom), 'official_geometry': _round(official),
        'area_km2': round(geo.area_km2(geom), 3), 'vertex_count': vertex_count(geom),
        'credit': cities[0]['credit'], 'new_city_node': node is None, 'state_name': sname,
        'problems': _problems(values, geom), 'special': None,
    }


def draft_special(data):
    kind = str(data.get('special_kind') or '')
    if kind not in SPECIAL_KINDS:
        raise InvalidRequest(f'special_kind must be one of {sorted(SPECIAL_KINDS)}.',
                             code='INVALID_KIND', field='special_kind')
    parent = _zone(data.get('zone'))
    while parent.zone_type != 'city' and parent.parent_id:
        parent = parent.parent
    if parent.zone_type != 'city' or not parent.is_active:
        raise InvalidRequest('A special area goes inside an active service area.',
                             code='PARENT_NOT_CITY', field='zone')
    place = boundary(data.get('place_ref'))
    shape_kind = str(data.get('shape') or ('boundary' if place['geometry'] else 'circle'))
    if shape_kind == 'boundary' and not place['geometry']:
        raise InvalidRequest('OpenStreetMap has only a point for this place; use a circle.',
                             code='NO_BOUNDARY', field='shape')
    if shape_kind == 'circle':
        try:
            radius = int(data.get('radius_m') or 2000)
        except (TypeError, ValueError):
            radius = 2000
        radius = max(200, min(5000, radius))
        official = circle(place['centre']['lat'], place['centre']['lng'], radius)
    else:
        radius = None
        official = tidy(shape(place['geometry']))
    edited = _edited(data.get('geometry'))
    geom = tidy(edited) if edited is not None else official
    parent_geom = _polygon_for_zone(parent)
    inside = bool(parent_geom is not None and geo.contains(parent_geom, geom))
    extend = None
    if not inside and parent_geom is not None:
        grown = extended(parent_geom, geom)
        extend = {'zone_id': parent.id, 'zone_code': parent.code, 'zone_name': parent.name,
                  'geometry': _round(grown),
                  'added_km2': round(geo.area_km2(grown) - geo.area_km2(parent_geom), 3)}
    spec = SPECIAL_KINDS[kind]
    name = f"{parent.name} {spec['word']}" if kind == 'airport' else place['name']
    values = {
        'code': special_code(parent.code, kind), 'name': name[:128], 'country': parent.country,
        'state_code': parent.state_code, 'city': parent.city, 'zone_type': 'subzone',
        'parent': parent.code, 'priority': PRIORITY['subzone'],
        'currency': parent.currency, 'timezone_name': parent.timezone_name,
        'distance_unit': parent.distance_unit, 'tax_mode': parent.tax_mode,
        'geo_node': parent.geo_node.code if parent.geo_node_id else None, 'is_active': True,
        'metadata': {'special_kind': kind, 'place_ref': place['ref'], 'place_name': place['name'],
                     'shape': shape_kind, 'radius_m': radius, 'boundary_credit': place['credit'],
                     'edited': edited is not None},
    }
    want_extend = bool(data.get('extend_parent')) and extend is not None
    check_parent = shape(extend['geometry']) if want_extend else parent_geom
    problems = _problems(values, geom, parent_geom=check_parent)
    if not inside and not want_extend:
        problems = [p for p in problems if p['code'] != 'CHILD_OUTSIDE_PARENT']
        problems.append({'code': 'OUTSIDE_PARENT',
                         'message': f"{place['name']} is outside {parent.name}. Extend {parent.name} "
                                    f'to include it, or pick another place.'})
    if want_extend:
        from .zone_workflow import check_world, clean_values, zone_values

        try:
            pvalues, pgeom, _a, _n = clean_values(
                {'polygon_geojson': extend['geometry'], 'market_override_reason': 'unchanged'},
                zone_values(parent))
            check_world(pvalues, pgeom, parent)
        except InvalidRequest as exc:
            problems.append({'code': getattr(exc, 'code', 'INVALID'),
                             'message': f'{parent.name} cannot grow that way: {getattr(exc, "message", exc)}'})
    return {
        'values': values, 'geometry': _round(geom), 'official_geometry': _round(official),
        'area_km2': round(geo.area_km2(geom), 3), 'vertex_count': vertex_count(geom),
        'credit': place['credit'], 'new_city_node': False, 'problems': problems,
        'special': {'inside': inside, 'parent': {'id': parent.id, 'code': parent.code, 'name': parent.name},
                    'extend': extend},
    }


def draft(data):
    kind = str((data or {}).get('kind') or '')
    if kind == 'city':
        return draft_city(data)
    if kind == 'special':
        return draft_special(data)
    raise InvalidRequest("kind must be 'city' or 'special'.", code='INVALID_KIND', field='kind')


OVERRIDABLE = ('name', 'code', 'currency', 'timezone_name', 'distance_unit', 'tax_mode')


def zone_input(data, d):
    """The `propose_create` input for draft `d`, with the maker's Advanced overrides."""
    values = dict(d['values'])
    values['polygon_geojson'] = d['geometry']
    overrides = data.get('overrides') or {}
    if not isinstance(overrides, dict):
        raise InvalidRequest('overrides must be an object.', code='INVALID_OVERRIDES', field='overrides')
    reason = str(data.get('override_reason') or '').strip()
    changed = {k: v for k, v in overrides.items() if k in OVERRIDABLE and v not in (None, '') and v != values.get(k)}
    if changed and len(reason) < 5:
        raise InvalidRequest('Say why you changed what was worked out (Advanced).',
                             code='OVERRIDE_REASON_REQUIRED', field='override_reason')
    values.update({k: (str(v).upper() if k in ('code', 'currency') else v) for k, v in changed.items()})
    if 'code' in changed and values['zone_type'] == 'city':
        values['geo_node'] = values['code']
    market = _market(values['country'], values['state_code'], None)
    worked_out = values['timezone_name'] != get_country(values['country']).default_timezone
    if changed or worked_out:
        values['market_override_reason'] = (
            reason or f"Worked out from the state ({values['state_code']}): {values['timezone_name']}")
    values['metadata'] = {**values.get('metadata', {}), 'overrides': sorted(changed),
                          'market_defaults': market}
    return values


def create(actor, data, *, http_request=None):
    from . import zone_workflow as flow

    d = draft(data)
    hard = [p for p in d['problems'] if p['code'] != 'OUTSIDE_PARENT' or not data.get('extend_parent')]
    if hard:
        raise InvalidRequest(hard[0]['message'], code=hard[0]['code'], field='geometry')
    raw = zone_input(data, d)
    extend = None
    if d['special'] and not d['special']['inside']:
        if not data.get('extend_parent') or not d['special']['extend']:
            raise InvalidRequest('The place is outside its service area; extend the area to include it.',
                                 code='OUTSIDE_PARENT', field='extend_parent')
        extend = d['special']['extend']
    new_node = None
    if d['new_city_node']:
        new_node = {'code': raw['geo_node'], 'name': raw['name'][:120],
                    'parent_code': f"{raw['country']}-{raw['state_code']}"}
    return flow.propose_create(actor, raw, reason=data.get('reason') or '', http_request=http_request,
                               extend_parent=extend, new_city_node=new_node)
