from django.urls import include, path
from rest_framework.routers import DefaultRouter

from servers.pricing.views import (
    RateCardViewSet,
    ServiceZoneViewSet,
    list_active_zones,
    quote,
)


from . import booking_fee_views, fee_plan_views, service_area_views, trip_charge_views
from .commission_views import (
    commission_matrix, config_list, config_update, fare_cards_overview, fare_cards_preview, regulation_preview,
    zone_areas_preview, zone_areas_view,
    regulation_list, regulation_update, state_cap_update,
    rule_detail, rule_preview, rule_submit, rules,
)
from .market_views import list_countries, public_fares
from .vehicle_admin import vehicle_class_detail, vehicle_classes
from .vehicle_views import list_vehicle_types

router = DefaultRouter()
router.register(r'admin/zones', ServiceZoneViewSet, basename='admin-zones')
router.register(r'admin/rate-cards', RateCardViewSet, basename='admin-rate-cards')

urlpatterns = [
    path('zones/', list_active_zones, name='public-zones'),
    path('countries/', list_countries, name='public-countries'),
    path('fares/', public_fares, name='public-fares'),
    path('vehicle-types/', list_vehicle_types, name='public-vehicle-types'),
    path('quote/', quote, name='fare-quote'),
    # Module 8: commission matrix / rules / config, and the fare-card overview.
    path('admin/commission/matrix/', commission_matrix, name='commission-matrix'),
    path('admin/commission/rules/', rules, name='commission-rules'),
    path('admin/commission/rules/<int:rule_id>/', rule_detail, name='commission-rule'),
    path('admin/commission/rules/<int:rule_id>/preview/', rule_preview,
         name='commission-rule-preview'),
    path('admin/commission/rules/<int:rule_id>/submit/', rule_submit,
         name='commission-rule-submit'),
    path('admin/commission/config/', config_list, name='commission-config'),
    path('admin/commission/config/<str:country>/', config_update,
         name='commission-config-update'),
    path('admin/commission/config/<str:country>/states/<str:state>/', state_cap_update,
         name='commission-state-cap-update'),
    path('admin/regulation/', regulation_list, name='regulation'),
    path('admin/fee-plans/', fee_plan_views.fee_plans_list, name='fee-plans'),
    path('admin/booking-fees/', booking_fee_views.booking_fees_list, name='booking-fees'),
    path('admin/booking-fees/preview/', booking_fee_views.booking_fees_preview, name='booking-fees-preview'),
    path('admin/booking-fees/edit/', booking_fee_views.booking_fees_edit, name='booking-fees-edit'),
    path('admin/trip-charges/', trip_charge_views.trip_charges_list, name='trip-charges'),
    path('admin/trip-charges/history/', trip_charge_views.trip_charges_history, name='trip-charges-history'),
    path('admin/trip-charges/preview/', trip_charge_views.trip_charges_preview, name='trip-charges-preview'),
    path('admin/trip-charges/edit/', trip_charge_views.trip_charges_edit, name='trip-charges-edit'),
    path('admin/fee-plans/simulate/', fee_plan_views.fee_plan_simulate, name='fee-plans-simulate'),
    path('admin/fee-plans/resolved/', fee_plan_views.fee_plans_resolved, name='fee-plans-resolved'),
    path('admin/fee-plans/<int:plan_id>/', fee_plan_views.fee_plan_detail, name='fee-plan'),
    path('admin/fee-plans/<int:plan_id>/impact/', fee_plan_views.fee_plan_impact, name='fee-plan-impact'),
    path('admin/fee-plans/<int:plan_id>/edit/', fee_plan_views.fee_plan_edit, name='fee-plan-edit'),
    path('admin/fee-plans/<int:plan_id>/discard/', fee_plan_views.fee_plan_discard, name='fee-plan-discard'),
    path('admin/fee-plans/<int:plan_id>/submit/', fee_plan_views.fee_plan_submit,
         name='fee-plan-submit'),
    path('admin/cost-per-trip/', fee_plan_views.cost_per_trip, name='cost-per-trip'),
    path('admin/fixed-costs/<str:country>/<str:month>/', fee_plan_views.fixed_cost_update,
         name='fixed-cost'),
    path('admin/regulation/<str:country>/preview/', regulation_preview, name='regulation-preview'),
    path('admin/regulation/<str:country>/', regulation_update,
         name='regulation-update'),
    path('admin/vehicle-classes/', vehicle_classes, name='vehicle-classes'),
    path('admin/vehicle-classes/<int:pk>/', vehicle_class_detail, name='vehicle-class'),
    path('admin/fare-cards/overview/', fare_cards_overview, name='fare-cards-overview'),
    path('admin/service-areas/states/', service_area_views.states_view, name='service-area-states'),
    path('admin/service-areas/cities/', service_area_views.cities_view, name='service-area-cities'),
    path('admin/service-areas/nearby/', service_area_views.nearby_view, name='service-area-nearby'),
    path('admin/service-areas/boundary/', service_area_views.boundary_view, name='service-area-boundary'),
    path('admin/service-areas/places/', service_area_views.places_view, name='service-area-places'),
    path('admin/service-areas/draft/', service_area_views.draft_view, name='service-area-draft'),
    path('admin/service-areas/preview/', service_area_views.preview_view, name='service-area-preview'),
    path('admin/service-areas/create/', service_area_views.create_view, name='service-area-create'),
    path('admin/zones/<int:zone_id>/areas/', zone_areas_view, name='zone-areas'),
    path('admin/zones/<int:zone_id>/areas/preview/', zone_areas_preview, name='zone-areas-preview'),
    path('admin/fare-cards/preview/', fare_cards_preview, name='fare-cards-preview'),
    path('', include(router.urls)),
]
