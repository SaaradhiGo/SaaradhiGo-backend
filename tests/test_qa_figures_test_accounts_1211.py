"""QA figures may count test accounts; production never does (CTO decision, 11 Dec).

Every QA rider and driver is a test account, so with the 22 Nov rule no QA trip reached the
dashboard or the reports. QA_FIGURES_INCLUDE_TEST_ACCOUNTS puts them back on QA. Production refuses
the setting at start-up (tests/test_production_boot_guards.py) and ignores it at run time. Seed trips
never count, and the city rules (`real_trips`) do not move with it.
"""
from django.test import override_settings

from base.test_data import figure_trips, real_trips, test_accounts_count_in_figures
from servers.reports.compute import _real, _real_user
from tests.test_production_boot_guards import _boot


def test_off_by_default_and_never_in_production():
    assert test_accounts_count_in_figures() is False
    with override_settings(QA_FIGURES_INCLUDE_TEST_ACCOUNTS=True, IS_PRODUCTION=True):
        assert test_accounts_count_in_figures() is False
    with override_settings(QA_FIGURES_INCLUDE_TEST_ACCOUNTS=True, IS_PRODUCTION=False):
        assert test_accounts_count_in_figures() is True


def test_figures_follow_the_setting_and_the_city_rule_does_not():
    from servers.ride.models import Trip

    qs = Trip.objects.all()
    off = str(figure_trips(qs).query)
    assert 'testaccount' in off and str(real_trips(qs).query) == off
    with override_settings(QA_FIGURES_INCLUDE_TEST_ACCOUNTS=True, IS_PRODUCTION=False):
        on = str(figure_trips(qs).query)
        assert 'testaccount' not in on and 'is_seed' in on      # seed trips still left out
        assert 'testaccount' in str(real_trips(qs).query)       # the city rule is unchanged
        assert 'test_account' not in str(_real('trip__')) and 'is_seed' in str(_real('trip__'))
        assert str(_real_user('user_id')) == str(_real_user('driver__user_id'))  # empty: everyone
    assert 'test_account' in str(_real()) and 'test_account' in str(_real_user('user_id'))


def test_production_refuses_to_start_with_it_on():
    rc, out = _boot(QA_FIGURES_INCLUDE_TEST_ACCOUNTS='true')
    assert rc != 0, 'production booted with QA figures counting test accounts'
    assert 'QA_FIGURES_INCLUDE_TEST_ACCOUNTS' in out
