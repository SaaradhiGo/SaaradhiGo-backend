"""QA only: why US test drivers cannot go online in the Treasure Valley, and (with --apply) the two
QA market rows that let them (22 Dec, US tester round).

Report (default, read-only): for every US driver account (phone +1): approved, home city, active
vehicle class, `requirements.blocking_unmet(online=True)` and `requirements.market_gates_unmet`;
the Idaho platform insurance; the US fee plans; the zone at Meridian and the classes it has fares for.
Ids, codes, classes and labels only: never a name, phone or email.

--apply (QA only, audited, idempotent):
  * a QA TEST platform insurance policy on the US-ID regulation row, when none is ready (the same
    labelled "not a real policy" values `seed_us_idaho_qa` writes);
  * a QA TEST driver fee plan for the Treasure Valley city (US-ID-TV) when no plan resolves there:
    per trip, $0 -- the owner has not approved a US rate (15 Nov ruling), so QA charges nothing
    rather than inventing one. Production never runs this.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

COMMAND = 'qa_us_market'
CITY = 'US-ID-TV'
#: Meridian, Idaho (city hall): where the tester rider and driver are.
MERIDIAN = (43.6121, -116.3915)
INSURANCE = {
    'insurer': 'QA TEST INSURER (not a real policy)', 'policy_number': 'QA-TEST-0000',
    'holder': 'platform', 'logged_in': '$50,000 / $100,000 / $25,000',
    'on_trip': '$1,000,000 combined', 'certificate_url': '', 'expires': '12/31/2027'}
PLAN_NOTE = 'QA TEST: no fee (not an approved rate)'


class Command(BaseCommand):
    help = 'QA: report what keeps US test drivers offline; --apply adds the QA fee plan and insurance.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='write the QA fee plan and insurance')

    def handle(self, *args, apply=False, **opts):
        if settings.IS_PRODUCTION or str(getattr(settings, 'ENVIRONMENT', '')).strip().lower() != 'qa':
            raise CommandError('QA only.')
        if apply:
            self._apply()
        self._report()

    # -- report ---------------------------------------------------------------------------------

    def _report(self):
        from servers.driver import requirements
        from servers.driver.models import Driver
        from servers.pricing.fee_plan_models import DriverFeePlan
        from servers.pricing.models import RateCard
        from servers.pricing.regulation import market_rules, platform_insurance_ready
        from servers.pricing.services import find_zone_for_point

        out = self.stdout.write
        rules = market_rules('US', 'ID')
        out(f'qa_us_market: insurance_required={rules["platform_insurance_required"]} '
            f'insurance_ready={platform_insurance_ready(rules)} fee_plan_required={rules["fee_plan_required"]}')
        for p in DriverFeePlan.objects.filter(country='US').order_by('scope_code', 'version'):
            out(f'  plan {p.id} scope={p.scope_code or "US"} v{p.version} {p.plan_type} status={p.status} '
                f'from={p.effective_from} to={p.effective_to} note={p.note!r}')
        zone = find_zone_for_point(*MERIDIAN)
        if zone is None:
            out('  meridian_zone=None')
        else:
            classes = sorted(RateCard.objects.filter(zone=zone, is_active=True)
                             .values_list('vehicle_type__type', flat=True))
            out(f'  meridian_zone={zone.code} fares_for={",".join(classes) or "none"}')
        drivers = (Driver.objects.filter(user_id__phone_number__startswith='+1')
                   .select_related('home_city', 'active_vehicle__vehicle_type_id').order_by('id'))
        for d in drivers:
            vehicle = d.active_vehicle
            vt = getattr(getattr(vehicle, 'vehicle_type_id', None), 'type', None)
            blocking = requirements.blocking_unmet(d, online=True)
            gates = requirements.market_gates_unmet(d)
            out(f'driver {d.id} approved={str(d.approved).lower()} home={getattr(d.home_city, "code", None)} '
                f'vehicle={vt} vehicle_status={getattr(vehicle, "approval_status", None)} '
                f'blocking_online={len(blocking)} ({"; ".join(blocking)}) '
                f'market_gates={len(gates)} ({"; ".join(gates)})')

    # -- apply ----------------------------------------------------------------------------------

    def _apply(self):
        from django.utils import timezone

        from servers.admin_audit.services import record_admin_action
        from servers.pricing.fee_plan_models import ACTIVE, PER_TRIP_FEE, DriverFeePlan
        from servers.pricing.fee_plans import local_day, resolve
        from servers.pricing.regulation import market_rules, platform_insurance_ready
        from servers.pricing.regulation_models import MarketRegulation

        reason = 'QA US tester round (qa_us_market): labelled QA test rows, never production.'
        done = []
        with transaction.atomic():
            if not platform_insurance_ready(market_rules('US', 'ID')):
                row, _ = MarketRegulation.objects.get_or_create(country='US', state_code='ID')
                row.platform_insurance = dict(INSURANCE)
                row.save(update_fields=['platform_insurance'])
                done.append('insurance')
            day = local_day('US')
            if resolve('US', [CITY, 'US-ID'], day) is None:
                last = DriverFeePlan.objects.filter(country='US', scope_code=CITY).order_by('-version').first()
                plan = DriverFeePlan.objects.create(
                    country='US', scope_code=CITY, plan_type=PER_TRIP_FEE,
                    amounts={'*': {'per_trip_fee_minor': 0}}, status=ACTIVE,
                    version=(last.version + 1) if last else 1, effective_from=day,
                    note=PLAN_NOTE, reason=reason, created_by_label=COMMAND, activated_at=timezone.now())
                done.append(f'fee_plan {plan.id}')
            if done:
                record_admin_action(None, action='qa_us_market_apply', target_type='market',
                                    target_id='US-ID', before={}, after={'wrote': done}, reason=reason)
        self.stdout.write(f'qa_us_market: applied {", ".join(done) or "nothing (already set)"}')
