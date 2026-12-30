"""Round 18: Service areas, the console's country -> state -> city flow over the zone model.

WHAT THESE PROVE (the boundary sources are mocked; nothing here touches the network)
  * Each boundary is fetched ONCE and kept (BoundaryCache); city searches are cached too.
  * A city search marks cities already inside an active area (covered_by), so areas never
    overlap by accident.
  * Several cities merge into one area: small gaps filled, one polygon; code, name, currency,
    timezone, distance unit, tax mode, priority are worked out (US-ID-TWF "Twin Falls area",
    USD, America/Boise, mi, additive).
  * Creating a NEW city's area adds the city as a DRAFT geo node in the same approval.
  * A special area inside its city: subzone, parent found, priority over the city, code
    IN-TG-HYD-AIRPORT; a quote point there resolves to it once approved.
  * A special area OUTSIDE its city is refused unless the maker extends the city; the extension
    rides in the same approval, gives the city a new revision, and the city's old revision can
    be restored afterwards (the QA test is put back the same way).
  * A special area's impact preview never has a drivers figure (None), only riders/cards/trips.
  * Advanced overrides need a reason; place references must be ones the server gave out.
  * Existing zones are untouched: a Hyderabad point resolves to IN-TG-HYD before and after.
"""
import pytest
from shapely.geometry import Point, shape

from servers.admin_access.models import GeoNode
from servers.pricing import boundary_sources as src
from servers.pricing.boundary_models import BoundaryCache
from servers.pricing.models import ServiceZone, ServiceZoneRevision
from servers.pricing.services import find_zone_for_point
from test_finance_actions import body_of, checker, error_code, get, post
from test_zones_module import approve, geo, poly, request_id_of, world  # noqa: F401 (fixtures)

pytestmark = [pytest.mark.django_db]

SA = '/api/v1/pricing/admin/service-areas'

# Three Idaho towns (schematic): Twin Falls, Kimberly 1.2 km east of it, Filer far west.
TWIN = poly(-114.52, 42.53, -114.40, 42.60)
KIMBERLY = poly(-114.385, 42.52, -114.34, 42.55)
FILER = poly(-114.64, 42.56, -114.60, 42.58)
# An airport-sized box inside the seeded Hyderabad polygon, and one ~4 km south of it.
INSIDE_HYD = poly(78.40, 17.21, 78.46, 17.27)
SOUTH_OF_HYD = poly(78.40, 17.08, 78.44, 17.11)

BOUNDARIES = {
    'tiger:1682810': ('Twin Falls', TWIN, src.TIGER_CREDIT, 42.56, -114.46),
    'tiger:1643300': ('Kimberly', KIMBERLY, src.TIGER_CREDIT, 42.535, -114.36),
    'tiger:1627460': ('Filer', FILER, src.TIGER_CREDIT, 42.57, -114.62),
    'osm:R10734455': ('Rajiv Gandhi International Airport', INSIDE_HYD, src.OSM_CREDIT, 17.24, 78.43),
    'osm:W999': ('Far Airfield', SOUTH_OF_HYD, src.OSM_CREDIT, 17.095, 78.42),
    'osm:N555': ('Bus point', None, src.OSM_CREDIT, 17.40, 78.48),
}


@pytest.fixture
def sources(monkeypatch):
    calls = {'boundary': 0, 'search': 0}

    def boundary(ref):
        calls['boundary'] += 1
        name, g, credit, lat, lng = BOUNDARIES[ref]
        return {'name': name, 'source': 'tiger' if ref.startswith('tiger') else 'osm', 'credit': credit,
                'geometry': g, 'centre': {'lat': lat, 'lng': lng}}

    def tiger_search(state, q, state_name):
        calls['search'] += 1
        return [{'ref': 'tiger:1682810', 'name': 'Twin Falls', 'kind': 'city', 'detail': 'City · Idaho',
                 'centre': {'lat': 42.56, 'lng': -114.46}}]

    def osm_city_search(country, state_name, q):
        return [{'ref': 'osm:R7868535', 'name': 'Hyderabad', 'kind': 'city', 'detail': 'City · Telangana',
                 'centre': {'lat': 17.36, 'lng': 78.47}}]

    def tiger_nearby(lat, lng, state_name, radius_km=40):
        return [{'ref': r, 'name': BOUNDARIES[r][0], 'kind': 'city', 'detail': 'City',
                 'centre': {'lat': BOUNDARIES[r][3], 'lng': BOUNDARIES[r][4]}}
                for r in ('tiger:1682810', 'tiger:1643300', 'tiger:1627460')]

    monkeypatch.setattr(src, 'tiger_boundary', lambda geoid: boundary(f'tiger:{geoid}'))
    monkeypatch.setattr(src, 'osm_boundary', boundary)
    monkeypatch.setattr(src, 'tiger_search', tiger_search)
    monkeypatch.setattr(src, 'osm_city_search', osm_city_search)
    monkeypatch.setattr(src, 'tiger_nearby', tiger_nearby)
    monkeypatch.setattr(src, 'osm_places', lambda kind, q, box: [
        {'ref': 'osm:R10734455', 'name': 'Rajiv Gandhi International Airport', 'kind': kind,
         'detail': 'Shamshabad', 'centre': {'lat': 17.24, 'lng': 78.43}, 'has_boundary': True}])
    from django.core.cache import cache
    cache.clear()
    return calls


def twin_falls_body(**over):
    body = {'kind': 'city', 'country': 'US', 'state': 'ID',
            'refs': ['tiger:1682810', 'tiger:1643300', 'tiger:1627460'], 'reason': 'Open Twin Falls'}
    body.update(over)
    return body


def airport_body(world, place='osm:R10734455', **over):
    body = {'kind': 'special', 'zone': world.hyd.id, 'special_kind': 'airport', 'place_ref': place,
            'shape': 'boundary', 'reason': 'Airport fee area'}
    body.update(over)
    return body


class TestLookups:
    def test_states_list_every_state_with_area_counts(self, world, sources):
        maker, _ = world.super
        india = get(maker, f'{SA}/states/?country=IN')['states']
        tg = next(s for s in india if s['code'] == 'TG')
        assert tg['name'] == 'Telangana' and tg['areas'] >= 1
        assert len(india) >= 36
        us = get(maker, f'{SA}/states/?country=US')['states']
        assert {'code': 'ID', 'name': 'Idaho'}.items() <= next(s for s in us if s['code'] == 'ID').items()

    def test_city_search_is_cached_and_marks_covered_cities(self, world, sources):
        maker, _ = world.super
        first = get(maker, f'{SA}/cities/?country=US&state=ID&q=Twin')
        again = get(maker, f'{SA}/cities/?country=US&state=ID&q=twin')
        assert first == again and sources['search'] == 1
        assert first['cities'][0]['covered_by'] is None
        assert 'Census' in first['credit']
        hyd = get(maker, f'{SA}/cities/?country=IN&state=TG&q=Hyder')['cities'][0]
        assert hyd['covered_by']['code'] == 'IN-TG-HYD'
        assert 'OpenStreetMap' in get(maker, f'{SA}/cities/?country=IN&state=TG&q=Hyder')['credit']

    def test_a_boundary_is_fetched_once(self, world, sources):
        maker, _ = world.super
        a = get(maker, f'{SA}/boundary/?ref=tiger:1682810')
        b = get(maker, f'{SA}/boundary/?ref=tiger:1682810')
        assert a == b and sources['boundary'] == 1
        assert BoundaryCache.objects.filter(ref='tiger:1682810').count() == 1
        assert a['area_km2'] > 50

    def test_place_refs_must_be_ones_the_server_gives_out(self, world, sources):
        maker, _ = world.super
        r = get(maker, f'{SA}/boundary/?ref=http://evil', expect=400)
        assert error_code(r) == 'INVALID_REF'

    def test_nearby_lists_other_cities_nearest_first(self, world, sources):
        maker, _ = world.super
        rows = get(maker, f'{SA}/nearby/?ref=tiger:1682810')['cities']
        assert [r['name'] for r in rows] == ['Kimberly', 'Filer']


class TestCityArea:
    def test_draft_merges_cities_and_works_everything_out(self, world, sources):
        maker, _ = world.super
        d = body_of(post(maker, f'{SA}/draft/', twin_falls_body(), expect=200))
        v = d['values']
        assert (v['code'], v['name'], v['currency'], v['timezone_name'], v['distance_unit'], v['tax_mode'],
                v['zone_type'], v['priority']) == ('US-ID-TWF', 'Twin Falls area', 'USD', 'America/Boise',
                                                  'mi', 'additive', 'city', 10)
        assert d['problems'] == [] and d['new_city_node'] is True
        merged = shape(d['geometry'])
        # Twin Falls and Kimberly are 1.2 km apart: the gap is filled, so they are one polygon.
        assert merged.contains(Point(-114.392, 42.54))
        assert all(merged.buffer(1e-6).contains(shape(g)) for g in (TWIN, KIMBERLY, FILER))
        # Filer does not touch the others: still one area, covering the ground between them.
        assert merged.geom_type == 'Polygon' and merged.contains(Point(-114.56, 42.565))
        # Filer does not touch the others: still one area, covering the ground between them.
        assert merged.geom_type == 'Polygon' and merged.contains(Point(-114.56, 42.565))

    def test_create_adds_the_city_as_a_draft_node_in_the_same_approval(self, world, sources):
        maker, _ = world.super
        r = post(maker, f'{SA}/create/', twin_falls_body(), expect=202)
        assert not ServiceZone.objects.filter(code='US-ID-TWF').exists()
        approve(request_id_of(r))
        zone = ServiceZone.objects.get(code='US-ID-TWF')
        node = GeoNode.objects.get(code='US-ID-TWF')
        assert (node.kind, node.status, node.parent.code) == ('city', 'draft', 'US-ID')
        assert zone.geo_node_id == node.id and zone.metadata['cities'] == ['Twin Falls', 'Kimberly', 'Filer']
        assert find_zone_for_point(42.56, -114.46).code == 'US-ID-TWF'
        assert find_zone_for_point(17.385, 78.4867).code == 'IN-TG-HYD'

    def test_an_edited_edge_is_what_is_saved(self, world, sources):
        maker, _ = world.super
        edited = poly(-114.53, 42.52, -114.39, 42.61)
        d = body_of(post(maker, f'{SA}/draft/', twin_falls_body(refs=['tiger:1682810'], geometry=edited),
                         expect=200))
        assert d['values']['name'] == 'Twin Falls' and shape(d['geometry']).equals(shape(edited))
        assert not shape(d['official_geometry']).equals(shape(edited))

    def test_overrides_need_a_reason(self, world, sources):
        maker, _ = world.super
        r = post(maker, f'{SA}/create/', twin_falls_body(overrides={'name': 'Magic Valley'}), expect=400)
        assert error_code(r) == 'OVERRIDE_REASON_REQUIRED'
        post(maker, f'{SA}/create/', twin_falls_body(overrides={'name': 'Magic Valley'},
                                                     override_reason='Local name'), expect=202)

    def test_city_ops_without_scope_cannot_create(self, world, sources):
        ops, _ = world.ops   # Hyderabad only
        r = post(ops, f'{SA}/create/', twin_falls_body())
        assert r.status_code in (403, 404)


class TestSpecialArea:
    def test_inside_its_city(self, world, sources):
        maker, _ = world.super
        d = body_of(post(maker, f'{SA}/draft/', airport_body(world), expect=200))
        v = d['values']
        assert (v['code'], v['zone_type'], v['parent'], v['priority'], v['name']) == (
            'IN-TG-HYD-AIRPORT', 'subzone', 'IN-TG-HYD', 100, 'Hyderabad airport')
        assert d['special']['inside'] is True and d['special']['extend'] is None and d['problems'] == []

    def test_preview_has_no_drivers_figure(self, world, sources):
        maker, _ = world.super
        p = body_of(post(maker, f'{SA}/preview/', airport_body(world), expect=200))
        assert p['kind'] == 'special' and p['drivers_whose_city_would_change'] is None
        assert 'riders_affected' in p and 'cards_newly_applying' in p
        # The console reads these names (it crashed on QA without `cards`).
        assert isinstance(p['cards'], list) and isinstance(p['transitions'], list)
        assert {'trips_scanned', 'trips_moved'} <= set(p)

    def test_preview_says_who_can_approve_it(self, world, sources, settings):
        """The console's approval label follows the real rule (round 18 QA: it said "approve this
        yourself" while another checker existed, and the server refused the self-approval)."""
        settings.APPROVALS_SOLO_SUPER_ADMIN = True
        settings.IS_PRODUCTION = False
        maker, _ = world.super
        first = body_of(post(maker, f'{SA}/preview/', airport_body(world), expect=200))['approval']
        assert first['self_approval'] is (first['other_checkers'] == 0)
        checker()  # a second operator who may check zone changes
        then = body_of(post(maker, f'{SA}/preview/', airport_body(world), expect=200))['approval']
        assert then['self_approval'] is False and then['other_checkers'] >= 1

    def test_approved_airport_wins_over_the_city_for_a_quote_point(self, world, sources):
        maker, _ = world.super
        approve(request_id_of(post(maker, f'{SA}/create/', airport_body(world), expect=202)))
        assert find_zone_for_point(17.24, 78.43).code == 'IN-TG-HYD-AIRPORT'
        assert find_zone_for_point(17.385, 78.4867).code == 'IN-TG-HYD'

    def test_outside_its_city_needs_the_city_extended(self, world, sources):
        maker, _ = world.super
        d = body_of(post(maker, f'{SA}/draft/', airport_body(world, 'osm:W999'), expect=200))
        assert d['special']['inside'] is False
        assert [p['code'] for p in d['problems']] == ['OUTSIDE_PARENT']
        ext = d['special']['extend']
        assert ext['zone_code'] == 'IN-TG-HYD' and ext['added_km2'] > 0
        assert shape(ext['geometry']).contains(shape(SOUTH_OF_HYD))
        r = post(maker, f'{SA}/create/', airport_body(world, 'osm:W999'), expect=400)
        assert error_code(r) == 'OUTSIDE_PARENT'

    def test_extension_rides_in_the_same_approval_and_can_be_put_back(self, world, sources):
        maker, _ = world.super
        before = shape(world.hyd.polygon_geojson)
        r = post(maker, f'{SA}/create/', airport_body(world, 'osm:W999', extend_parent=True), expect=202)
        world.hyd.refresh_from_db()
        assert shape(world.hyd.polygon_geojson).equals(before)          # nothing until approved
        approve(request_id_of(r))
        world.hyd.refresh_from_db()
        assert shape(world.hyd.polygon_geojson).contains(shape(SOUTH_OF_HYD))
        assert find_zone_for_point(17.095, 78.42).code == 'IN-TG-HYD-AIRPORT'
        revs = list(ServiceZoneRevision.objects.filter(zone=world.hyd).order_by('version'))
        assert revs[-1].kind == 'update' and revs[-1].approval_request_id == request_id_of(r)
        # Put back: switch the airport off, then restore Hyderabad's earlier revision.
        airport = ServiceZone.objects.get(code='IN-TG-HYD-AIRPORT')
        approve(request_id_of(post(maker, f'/api/v1/pricing/admin/zones/{airport.id}/deactivate/',
                                   {'reason': 'Test over'}, expect=202)))
        approve(request_id_of(post(maker, f'/api/v1/pricing/admin/zones/{world.hyd.id}/restore/',
                                   {'version': revs[-2].version, 'reason': 'Test over'}, expect=202)))
        world.hyd.refresh_from_db()
        assert shape(world.hyd.polygon_geojson).equals(before)

    def test_a_place_with_only_a_point_uses_a_circle(self, world, sources):
        maker, _ = world.super
        r = post(maker, f'{SA}/draft/', airport_body(world, 'osm:N555', special_kind='bus_stand'), expect=400)
        assert error_code(r) == 'NO_BOUNDARY'
        d = body_of(post(maker, f'{SA}/draft/', airport_body(world, 'osm:N555', special_kind='bus_stand',
                                                             shape='circle', radius_m=800), expect=200))
        assert d['values']['code'] == 'IN-TG-HYD-BUS' and 1.5 < d['area_km2'] < 2.5
        assert d['values']['metadata']['radius_m'] == 800
