"""Fleet maker-checker actions: the country switch (§6.1) and a cash shortfall decision (§2.1).

Both always need a second person who also holds fleet.manage. The shortfall decision only records
confirm or waive; charging the driver is the ledger work of L4.
"""
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from servers.admin_audit.services import record_admin_action
from servers.approvals import registry
from servers.approvals.service import InvalidRequest, NotPermitted, require_approval_or_execute

FLEET_TOGGLE = 'market.fleet_toggle'
CASH_SHORTFALL = 'fleet.cash_shortfall'


def _reason(reason):
    if len((reason or '').strip()) < 5:
        raise InvalidRequest('Say why, in a few words.', code='REASON_REQUIRED', field='reason')


def propose_toggle(actor, *, country, enabled, reason, http_request=None):
    from servers.approvals.scope import country_node, may_act
    from servers.pricing.regulation_models import MarketRegulation

    from .rules import fleet_enabled

    country = str(country or '').upper()
    _reason(reason)
    node = country_node(country)
    if node is None or not MarketRegulation.objects.filter(country=country, state_code='').exists():
        raise InvalidRequest('No such market.', code='UNKNOWN_COUNTRY', field='country')
    if not may_act(actor, 'fleet.manage', node):
        raise NotPermitted(f'You do not hold fleet.manage over {country}.', code='SCOPE_NOT_HELD', field='country')
    current = fleet_enabled(country)
    if current == bool(enabled):
        raise InvalidRequest('That is already the setting.', code='NO_CHANGE', field='enabled')
    words = {True: 'On', False: 'Off (driver-owned cars only)'}
    display = {'changes': [{'label': f'Fleet cars in {country}', 'from': words[current],
                            'to': words[bool(enabled)]}],
               'effective': 'From approval. Driver-owned cars are not affected.'}
    return require_approval_or_execute(
        FLEET_TOGGLE, actor=actor, country=country, scope_node=node,
        target_type='market_regulation', target_id=country,
        payload={'country': country, 'enabled': bool(enabled), 'before': current, 'display': display},
        idempotency_key=f'fleet_toggle:{country}:{int(bool(enabled))}:{timezone.now():%Y%m%d%H%M%S}',
        reason=reason, http_request=http_request)


@registry.register(FLEET_TOGGLE)
def execute_toggle(request_row):
    from servers.pricing.regulation_models import MarketRegulation

    p = request_row.payload or {}
    with transaction.atomic():
        row = MarketRegulation.objects.select_for_update().get(country=p['country'], state_code='')
        before = row.fleet_enabled
        row.fleet_enabled = bool(p['enabled'])
        row.version += 1
        row.save(update_fields=['fleet_enabled', 'version', 'updated_at'])
        record_admin_action(None, action='market_fleet_toggled', target_type='market_regulation',
                            target_id=p['country'], before={'fleet_enabled': before},
                            after={'fleet_enabled': row.fleet_enabled},
                            reason=request_row.decision_reason or request_row.request_reason)
    return {'country': row.country, 'fleet_enabled': row.fleet_enabled}


def propose_shortfall_decision(actor, shortfall, *, decision, reason, http_request=None):
    from .access import owner_node

    if decision not in ('confirm', 'waive'):
        raise InvalidRequest('decision is confirm or waive.', code='INVALID_DECISION', field='decision')
    _reason(reason)
    if shortfall.status != 'pending':
        raise InvalidRequest('This shortfall is already decided.', code='ALREADY_DECIDED', field='status')
    owner = shortfall.fleet_owner
    to = 'Confirmed (the driver is charged once fleet money ships)' if decision == 'confirm' else 'Waived'
    display = {'changes': [{'label': f'Cash shortfall on shift {shortfall.shift_id}', 'from': 'Pending', 'to': to}]}
    outcome = require_approval_or_execute(
        CASH_SHORTFALL, actor=actor, country=owner.country, scope_node=owner_node(owner),
        target_type='fleet_cash_shortfall', target_id=str(shortfall.id),
        payload={'shortfall_id': shortfall.id, 'decision': decision, 'display': display},
        idempotency_key=f'fleet_shortfall:{shortfall.id}:{decision}', reason=reason, http_request=http_request)
    type(shortfall).objects.filter(pk=shortfall.pk).update(approval_request_id=outcome.request.id)
    return outcome


@registry.register(CASH_SHORTFALL)
def execute_shortfall(request_row):
    from .models import CashShortfall

    if request_row.self_approved or (request_row.checker_id and request_row.checker_id == request_row.maker_id):
        # §2.1: the maker cannot check, even where a solo Super Admin may approve their own requests.
        raise registry.ExecutionRefused('MAKER_CANNOT_CHECK', 'A different person must decide a cash shortfall.')
    p = request_row.payload or {}
    with transaction.atomic():
        row = CashShortfall.objects.select_for_update().get(pk=p['shortfall_id'])
        if row.status != 'pending':
            raise registry.ExecutionRefused('ALREADY_DECIDED', 'This shortfall is already decided.')
        row.status = 'confirmed' if p['decision'] == 'confirm' else 'waived'
        row.decided_by = get_user_model().objects.filter(pk=request_row.checker_id).first()
        row.decided_at = timezone.now()
        row.decision_reason = request_row.request_reason or ''
        row.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_reason'])
        record_admin_action(None, action=f'fleet_cash_shortfall_{row.status}', target_type='fleet_cash_shortfall',
                            target_id=row.id, before={'status': 'pending'},
                            after={'status': row.status, 'amount_minor': row.amount_minor, 'currency': row.currency},
                            reason=request_row.decision_reason or request_row.request_reason)
    return {'shortfall_id': row.id, 'status': row.status}
