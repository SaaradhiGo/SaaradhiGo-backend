"""Round 21: the console trip Money tab names a US trip's sales tax and regulatory fee.

It read "Tax $0.00 (GST stub)" on a US trip whose charge held tax and the per-trip fee. The split is
the settlement one (servers.pricing.promo_tax.settlement_split); India keeps its GST line only.
TEST-ONLY NUMBERS: 8.25 percent tax, 0.50 fee (the worked example in test_rulings_2759.py).
"""

import pytest

from servers.ride.admin_trips import _fare_minor
from test_operator_end_us_tax import us, us_started  # noqa: F401 - fixtures and helpers
from test_rulings_2759 import us825, us_trip  # noqa: F401
from test_sos_support_zones_matrix import geo, operator  # noqa: F401 - fixtures
from test_stale_started_release import card, started  # noqa: F401
from test_stale_trip_actions import world  # noqa: F401 - fixture

pytestmark = pytest.mark.django_db


def test_us_trip_money_names_tax_and_fee(us825):  # noqa: F811
    trip = us_trip(us825, fare=2215)
    money = _fare_minor(trip)
    assert money['charged_minor'] == 2215
    assert (money['pretax_minor'], money['sales_tax_minor'], money['regulatory_fee_minor']) == (
        2000, 165, 50)
    assert money['pretax_minor'] + money['sales_tax_minor'] + money['regulatory_fee_minor'] == 2215


def test_india_trip_has_no_us_tax_lines(world):  # noqa: F811
    trip = world['ghost']('in_progress')
    money = _fare_minor(trip)
    assert money['sales_tax_minor'] is None
    assert money['regulatory_fee_minor'] is None
    assert money['pretax_minor'] is None
    assert money['tax_stub'] is True
