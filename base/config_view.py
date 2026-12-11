"""Public client-config endpoint.

GET /api/v1/config/ returns a small, public JSON blob the mobile + web
clients read once at startup to discover server-side feature flags.
Keeping this on the server (instead of compile-time constants in the
app) means we can flip a flag without a new app release.

Currently exposes:
  - wallet.topups_enabled            -- master switch for the rider
                                        wallet top-up flow. False in
                                        Phase-0 (closed-loop credits
                                        posture, ADR-0003).
  - wallet.credits_only              -- explicit signal to the UI that
                                        only refund/promo/support
                                        credits are available.
  - wallet.balance_cap               -- max rupee credit balance.
  - wallet.refund_modes              -- modes the refund endpoint
                                        understands ('original',
                                        'credit').
  - service_area.public_zones_url    -- where to fetch the list of
                                        active ServiceZones.

Add a new key here when you ship a new feature flag. NEVER put a
secret in this payload -- the endpoint is unauthenticated by design.
"""

from django.views.decorators.http import require_GET
from django.conf import settings
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny

from base import legal_entity
from base.utils import success_response


def _brand():
    """The customer-facing product name.

    A helper rather than an inline getattr so the brand can be interpolated
    without nesting quotes inside an f-string, which is a syntax error before
    Python 3.12.
    """
    from django.conf import settings

    return getattr(settings, 'PLATFORM_BRAND_NAME', 'SaaradhiGo')


def _public_markets():
    from servers.pricing.regulation import market_rules
    from servers.pricing.regulation_models import MarketRegulation

    out = {}
    for row in MarketRegulation.objects.exclude(state_code='').only('country', 'state_code'):
        r = market_rules(row.country, row.state_code)
        agent = {k: v for k, v in (r['service_agent'] or {}).items() if k in ('name', 'address', 'phone') and v}
        out[f'{row.country}-{row.state_code}'] = {
            'cash_allowed': r['cash_allowed'], 'tips_enabled': r['tips_enabled'],
            'tip_presets': r['tip_presets'] if r['tips_enabled'] else [],
            **({'service_agent': agent} if agent else {}),
        }
    return out


@api_view(['GET'])
@permission_classes([AllowAny])
def public_config(request):
    return success_response(
        {
            'wallet': {
                'topups_enabled': bool(getattr(settings, 'WALLET_TOPUPS_ENABLED', False)),
                'credits_only': not bool(getattr(settings, 'WALLET_TOPUPS_ENABLED', False)),
                'balance_cap': str(getattr(settings, 'RIDER_CREDIT_BALANCE_CAP', '2000.00')),
                'credit_expiry_days': int(getattr(settings, 'RIDER_CREDIT_EXPIRY_DAYS', 365)),
                'refund_modes': ['original', 'credit'],
                # The rider's wallet label comes from here, which is why the app
                # showed "VahanGo Credits" -- the server told it to.
                'display_name': _brand() + ' Credits',
            },
            'service_area': {
                'public_zones_url': '/api/v1/pricing/zones/',
            },
            # The operating entity per market (13 Nov): footer, About and Contact, both apps' About.
            # Only configured values appear; unset ones are absent, never blank.
            'legal': legal_entity.all_markets(),
            # 14 Nov (USA): what the public pages say per state: the agent for service of process
            # (Idaho 49-3705), no cash, tips, the emergency number. Only configured values.
            'markets': _public_markets(),
        },
        status.HTTP_200_OK,
    )


@require_GET
def markets_json(request):
    """GET /markets.json and /api/v1/markets/: every market's hosts, for the apps and the website
    to choose the API host by the country picked at sign-in (Phase 3). Public; no personal data."""
    from django.http import JsonResponse

    from base.deployment_markets import markets_document

    response = JsonResponse(markets_document())
    response['Cache-Control'] = 'public, max-age=300'
    return response
