"""Test trips and test accounts never count in a figure (owner, 22 Nov).

"Exclude test trips and test accounts from every figure (flag them in the data and filter
centrally)." A test trip is a seed trip (`Trip.is_seed`) or one whose rider or driver account is
listed in `TestAccount` (`manage.py mark_test_accounts`).

Two readers:
  * `figure_trips` -- every overview, dashboard, rollup and report number. On QA only, with
    QA_FIGURES_INCLUDE_TEST_ACCOUNTS on (11 Dec), test accounts count there too, because every QA
    rider and driver is one. Seed trips never count. Production refuses the setting at start-up.
  * `real_trips` -- rules that must not move with that setting (a city that ran a real trip can
    only be paused, never un-launched).
"""


def test_accounts_count_in_figures():
    """True only outside production with QA_FIGURES_INCLUDE_TEST_ACCOUNTS on."""
    from django.conf import settings

    return (bool(getattr(settings, 'QA_FIGURES_INCLUDE_TEST_ACCOUNTS', False))
            and not getattr(settings, 'IS_PRODUCTION', True))


def real_trips(queryset):
    """`queryset` (of Trip) without seed trips or trips by test accounts."""
    return (queryset.exclude(is_seed=True)
            .exclude(user_id__test_account__isnull=False)
            .exclude(driver_id__user_id__test_account__isnull=False))


def figure_trips(queryset):
    """The trips a figure counts: `real_trips`, or every non-seed trip on QA with the setting on."""
    if test_accounts_count_in_figures():
        return queryset.exclude(is_seed=True)
    return real_trips(queryset)
