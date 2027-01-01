from django.urls import path

from . import payout_hold_views
from .admin_refunds import finance_refunds
from .views import (
    create_order, verify_payment, payment_webhook, payout_webhook, payment_history, refund_payment,
    switch_payment_method, retry_payment, pending_payments
)
from .admin_views import admin_list_transactions
from .admin_actions import (
    driver_adjust, payout_approve, payout_bulk, payout_config_preview, payout_config_propose, payout_hold_release,
    payout_investigation,
    payout_recheck, payout_reject, payout_retry, rider_wallet_credit,
)
from .admin_finance import (
    finance_driver_ledger, finance_export, finance_overview, finance_payment_detail,
    finance_unsettled_retry,
    finance_payments, finance_payout_config, finance_payout_detail, finance_payouts,
    finance_reconciliation, finance_reconciliation_items, finance_reconciliation_resolve,
    finance_reconciliation_rerun,
    finance_settlements,
)

from . import card_hold  # noqa: E402
from . import saved_cards  # noqa: E402

urlpatterns = [
    # 14 Nov (USA): the card hold at booking.
    # 22 Dec (owner): the card is saved once, nothing charged before a driver accepts.
    path('card/setup/', saved_cards.setup_view),
    path('card/setup/confirm/', saved_cards.confirm_view),
    path('card/methods/', saved_cards.methods_view),
    path('card/methods/<int:card_id>/default/', saved_cards.default_view),
    path('card/methods/<int:card_id>/', saved_cards.remove_view),
    path('card/hold/', card_hold.hold_view),
    path('card/hold/<int:hold_id>/', card_hold.hold_status_view),
    # 15 Nov: a rider's unpaid last trip (shown before booking) and paying it.
    path('unpaid/', card_hold.unpaid_view),
    path('unpaid/pay/', card_hold.pay_unpaid_view),
    # 17 Dec: every completed trip the rider still pays by checkout (India), at any age.
    path('unpaid/trips/', card_hold.unpaid_trips_view),
    path('create-order/', create_order),
    path('verify/', verify_payment),
    path('webhook/', payment_webhook),
    path('payout-webhook/', payout_webhook),
    path('history/', payment_history),
    path('refund/', refund_payment),
    path('switch/', switch_payment_method),
    path('retry/', retry_payment),
    path('pending/', pending_payments),
    
    # Admin Panel APIs
    path('admin/payments/', finance_payments),
    path('admin/payments/<int:payment_id>/', finance_payment_detail),
    path('admin/transactions/', admin_list_transactions),
    # Finance read side (module 7, part A). Scope: servers/payments/scope.py.
    path('admin/settlements/', finance_settlements),
    path('admin/payouts/', finance_payouts),
    path('admin/payouts/<int:payout_id>/', finance_payout_detail),
    # Finance write side (module 7, part B). Every money write is a maker-checker request.
    path('admin/payouts/bulk-action/', payout_bulk),
    path('admin/payouts/<int:payout_id>/approve/', payout_approve),
    path('admin/payouts/<int:payout_id>/reject/', payout_reject),
    path('admin/payouts/<int:payout_id>/retry/', payout_retry),
    path('admin/payouts/<int:payout_id>/investigation/', payout_investigation),
    path('admin/payouts/<int:payout_id>/recheck/', payout_recheck),
    path('admin/drivers/<int:driver_id>/adjust/', driver_adjust),
    path('admin/drivers/<int:driver_id>/payout-hold/', payout_hold_views.driver_payout_hold),
    path('admin/riders/<int:rider_id>/wallet-credit/', rider_wallet_credit),
    path('admin/payout-config/<str:country>/preview/', payout_config_preview),
    path('admin/payout-config/<str:country>/', payout_config_propose),
    path('admin/payout-holds/<int:hold_id>/release/', payout_hold_release),
    path('admin/drivers/<int:driver_id>/ledger/', finance_driver_ledger),
    path('admin/overview/', finance_overview),
    path('admin/refunds/', finance_refunds),
    path('admin/unsettled/<int:trip_id>/retry/', finance_unsettled_retry),
    path('admin/reconciliation/', finance_reconciliation),
    path('admin/reconciliation/items/', finance_reconciliation_items),
    path('admin/reconciliation/rerun/', finance_reconciliation_rerun),
    path('admin/reconciliation/items/<int:item_id>/resolve/', finance_reconciliation_resolve),
    path('admin/payout-config/', finance_payout_config),
    path('admin/export/<str:kind>/', finance_export),
]
