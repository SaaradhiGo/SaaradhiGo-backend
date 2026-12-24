from django.conf import settings
from .console_prefs import console_preferences, my_theme
from django.urls import path
from .ws_ticket import ws_ticket
from .avatars import avatar_view
from .views import (
    request_otp,
    verify_phone,
    login as token,
    refresh,
    logout,
    update_user,
    get_user_profile,
    update_bank_details,
)
from .admin_views import admin_list_users, admin_login
from . import data_request_views as data_requests
from .dpdp_views import me_export, me_delete
from .email_auth_views import email_login
from .invite_views import invite_operator, invite_test_driver, invite_test_rider
from .mfa_views import mfa_status, regenerate_recovery_codes
from .session_views import my_sessions, sign_out_others
from .password_views import (
    change_password,
    confirm_email_verification,
    forgot_password,
    request_email_verification,
    reset_password,
)

from .logout_all_views import logout_all
from .phone_change_views import change_phone
from .registration_views import register_with_email
from .role_views import me_ride

urlpatterns = [
    path('otp/', request_otp),
    # Proves a number for email sign-up; creates nothing (AUDIT 27.78, H4).
    path('otp/verify/', verify_phone),
    path('login/', token),
    path('refresh/', refresh),
    path('logout/', logout),
    path('logout/all/', logout_all),
    path('ws-ticket/', ws_ticket, name='ride_ws_ticket'),
    path('update/', update_user),
    path('profile/', get_user_profile),
    path('users/<int:user_id>/avatar/', avatar_view),
    # The sign-in number changes only with a proof from otp/verify/ for the new one.
    path('phone/change/', change_phone),
    path('bank-details/', update_bank_details),
    path('admin/users/', admin_list_users),
    path('admin/login/', admin_login),
    # DPDP Act 2023 data-subject endpoints.
    path('me/export/', me_export),
    path('me/delete/', me_delete),
    # 13 Nov: a driver books with the account they have; adds the rider role.
    path('me/ride/', me_ride),

    # Email + password. Additive: every path above is unchanged, and
    # phone+OTP remains the primary route for riders and drivers.
    path('email/register/', register_with_email),
    path('email/login/', email_login),
    path('email/verify/request/', request_email_verification),
    path('email/verify/confirm/', confirm_email_verification),
    path('password/change/', change_password),
    path('password/forgot/', forgot_password),
    path('password/reset/', reset_password),

    # Operator invites: `admin.manage` plus a fresh second factor. No
    # password is ever generated or returned -- see invite_views.
    path('admin/invite/', invite_operator),

    # Data export and erasure requests (privacy.manage); see data_request_views.
    path('admin/data-requests/', data_requests.data_requests),
    path('admin/data-requests/<int:pk>/', data_requests.data_request_detail),
    path('admin/data-requests/<int:pk>/export/', data_requests.data_request_export),
    path('admin/data-requests/<int:pk>/erase/', data_requests.data_request_erase),
    path('admin/data-requests/<int:pk>/refuse/', data_requests.data_request_refuse),

    # The signed-in operator's OWN second factor: status, and a fresh set
    # of recovery codes against a live authenticator code. Self-service,
    # so gated like `admin-access/me/` (token + is_operator inside) rather
    # than on a capability -- see mfa_views and the allowlist in
    # tests/test_admin_namespace_is_gated.py.
    path('admin/mfa/status/', mfa_status),
    # 25 Nov: My security sessions; outside admin/ like logout-all (self-service, is_operator inside).
    path('sessions/', my_sessions),
    path('sessions/sign-out-others/', sign_out_others),
    path('console-preferences/', console_preferences),
    # Any signed-in account's own Light/Dark choice (23 Nov), the same stored value.
    path('theme/', my_theme),
    path('admin/mfa/recovery-codes/regenerate/', regenerate_recovery_codes),
]


def qa_only_urlpatterns():
    """Routes that exist OUTSIDE production only.

    Rider and driver TEST-account creation (owner's ruling, 2026-10-28):
    the endpoint does not exist in production builds, and on QA needs
    `rider.write` / `driver.write`. Decided at URLconf build time from
    `settings.IS_PRODUCTION`, so in production the URL does not resolve at
    all -- there is nothing to misconfigure or to gate. The views refuse
    with 404 as well, as a second lock. `tests/test_production_boot_guards`
    resolves these paths in a production-shaped boot and expects
    Resolver404.
    """
    if getattr(settings, 'IS_PRODUCTION', False):
        return []
    return [
        path('admin/invite/test-rider/', invite_test_rider),
        path('admin/invite/test-driver/', invite_test_driver),
    ]


urlpatterns += qa_only_urlpatterns()