import logging
import re
from rest_framework import status
from rest_framework.decorators import (
    api_view, permission_classes, parser_classes, throttle_classes,
)
from base.utils import (
    success_response, error_response, generate_otp,
)
from django.conf import settings
from base.throttles import (
    OtpRequestThrottle, OtpRequestBurstThrottle, OtpVerifyThrottle,
)
from django.core.cache import cache
from django.contrib.auth import get_user_model
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken
from .serializers import UserModelSerializer
from django.db import transaction, IntegrityError
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from .refresh_replay import redeem_unanswered, remember_successor, revoke_unanswered
from servers.rider.models import Rider
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from servers.driver.models import Driver
from servers.driver.serializers import has_valid_driver_name, is_valid_driver_name
from base.media import resolve_file_input

logger = logging.getLogger(__name__)
user_model = get_user_model()

# Valid roles for user accounts
# Every role the system knows about.
VALID_ROLES = ['rider', 'driver', 'admin']

# The roles a CLIENT may ask to be created as. 'admin' is deliberately absent:
# an operator account approves driver KYC and releases payouts, so it cannot be
# self-served by anyone who can receive an SMS. See the comment at the role check
# in `request_otp` for what this used to allow.
SELF_SERVICE_ROLES = ['rider', 'driver']
PHONE_REGEX = re.compile(r'^\+?1?\d{9,15}$')
OTP_EXPIRY = 600  # 10 minutes
MAX_OTP_ATTEMPTS = 5


def _validate_phone_number(phone_number):
    """
    Validate phone number format.
    
    Args:
        phone_number: Phone number string
    
    Returns:
        tuple: (is_valid, error_message)
    """
    if not phone_number or not isinstance(phone_number, str):
        return False, "Phone number must be a non-empty string"
    
    if not PHONE_REGEX.match(phone_number):
        return False, "Invalid phone number format. Use E.164 format (e.g., +919876543210)"
    
    return True, None


@api_view(['POST'])
@throttle_classes([OtpRequestBurstThrottle, OtpRequestThrottle])
def request_otp(request):
    """
    Request OTP for authentication.

    Rate limits (per phone_number, configured in settings.REST_FRAMEWORK):
      - 1 request per 30 seconds (anti-spam burst)
      - 5 requests per hour (sustained cap)
    Without these, an attacker could repeatedly request OTPs to either
    exhaust the SNS budget or reset the verify-attempt counter.
    
    Expected request data:
    {
        "phone_number": str (E.164 format, required),
        "role": str (optional, default: "rider")
    }
    """
    try:
        phone_number = request.data.get('phone_number', None)
        role = request.data.get('role', 'rider')
        
        # Validate phone number
        if phone_number is None:
            logger.warning("OTP request without phone number")
            return error_response(
                code="AUTH_MISSING_DETAILS",
                message='Phone number is required',
                field='phone_number',
                issue='Phone number is mandatory',
                status=status.HTTP_400_BAD_REQUEST
            )
        
        is_valid, error_msg = _validate_phone_number(phone_number)
        if not is_valid:
            logger.warning(f"Invalid phone number format: {phone_number[:5]}***")
            return error_response(
                code="AUTH_INVALID_PHONE",
                message=error_msg,
                field='phone_number',
                issue='Invalid phone number format',
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Validate role.
        #
        # SELF_SERVICE_ROLES, not VALID_ROLES. 'admin' is a role the system has;
        # it is not a role a client may ASK FOR. Accepting it here was a
        # privilege escalation: this endpoint caches the requested role, /login/
        # creates the user with it, and IsAdmin then granted operator access on
        # role alone. Demonstrated end to end before the fix -- a fresh phone
        # number requesting role=admin reached the KYC queue, the withdrawal
        # queue, every trip, live driver locations and the operations dashboard,
        # all HTTP 200.
        #
        # Operator accounts are created by `manage.py bootstrap_qa_operator` or
        # by an existing operator. Never by asking.
        if role not in SELF_SERVICE_ROLES:
            # Deliberately the same shape of refusal as any other bad role, so
            # this does not become a probe for which privileged roles exist.
            logger.warning(f"Invalid role requested: {role}")
            return error_response(
                code="AUTH_INVALID_ROLE",
                message=f'Role must be one of {SELF_SERVICE_ROLES}',
                field='role',
                issue='Invalid role specified',
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Phase 3: a number of a market this deployment does not serve is sent to its own host,
        # before any SMS leaves (base/deployment_markets.py).
        from base.deployment_markets import MarketNotServed, require_phone
        try:
            require_phone(phone_number)
        except MarketNotServed as exc:
            return error_response(code='MARKET_NOT_SERVED', message=str(exc.detail), field='phone_number',
                                  issue=f'Market {exc.market or "unknown"} is not served here', status=status.HTTP_403_FORBIDDEN)

        # Module 15: a build below the minimum supported version is told to update (426), but ONLY
        # when it sends X-App-Version; an absent header is allowed so current apps keep working.
        from servers.platform_ops import versions as app_versions
        update = app_versions.check_request(request, role)
        if update is not None:
            return app_versions.update_required_response(update)

        # Test-phone bypass: if this phone is configured in
        # settings.TEST_PHONE_NUMBERS, use the operator-supplied fixed OTP
        # and skip the AWS SNS round-trip. The login path is unchanged —
        # the cache is populated identically — so attempt counters,
        # role binding, expiry, and post-login flows all still work.
        # Empty TEST_PHONE_NUMBERS (the production default) = no bypass.
        test_otp = settings.TEST_PHONE_NUMBERS.get(phone_number)

        # 17 Nov (PROD before SMS keys): production with no SMS route for this market says so,
        # rather than answering "OTP sent" for a message that cannot leave.
        from servers.notifications.direct import sms as direct_sms
        if not test_otp and direct_sms.sms_route_missing(phone_number):
            logger.warning('otp_refused reason=sms_not_configured')
            return error_response(
                code='SMS_NOT_CONFIGURED',
                message="Sign-in by text message isn't available yet. We're launching soon.",
                field='phone_number', issue='No SMS provider is configured for this market.',
                status=status.HTTP_503_SERVICE_UNAVAILABLE)

        # Round 20 (owner): at most 20 real sign-in codes per number a day outside production. Counted
        # only when a code is really queued (below), never for a refused or throttled request, so
        # nobody can lock a real number out by spamming it.
        if not test_otp and direct_sms.otp_daily_limit_reached(phone_number):
            logger.warning('otp_refused reason=daily_limit')  # never the number
            return error_response(
                code='AUTH_OTP_DAILY_LIMIT',
                message='Too many codes for this number today. Please try again tomorrow.',
                field='phone_number', issue='Daily sign-in code limit reached',
                status=status.HTTP_429_TOO_MANY_REQUESTS)

        # Round 22 (owner): a number this environment cannot text (QA: US numbers until Twilio) is
        # told so now, never answered "code sent" for a text that is then dropped.
        if not test_otp and not direct_sms.otp_can_reach(phone_number):
            from base import sms_templates
            us = sms_templates.country_of_phone(phone_number) == 'US'
            logger.warning('otp_refused reason=number_not_textable')  # never the number
            return error_response(
                code='SMS_NOT_AVAILABLE',
                message=("Codes by text aren't available for US numbers yet. Sign in with your email and password."
                         if us else "We can't text a code to this number yet. Sign in with your email and password."),
                field='phone_number', issue='This environment does not text this number.',
                status=status.HTTP_403_FORBIDDEN)

        if test_otp:
            otp = test_otp
            task_id = 'test-phone-no-sms'
            logger.info(
                f"OTP test-phone bypass for {phone_number[:5]}*** — "
                f"no SMS sent"
            )
        else:
            # Generate OTP
            otp = generate_otp(6)
            if not otp:
                logger.error("Failed to generate OTP")
                return error_response(
                    code="AUTH_OTP_GENERATION_FAILED",
                    message='Failed to generate OTP',
                    field='otp',
                    issue='OTP generation error',
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR
                )

        # Store in cache (test phones and real phones share this path)
        cache.set(
            f'otp_role_{phone_number}',
            {'otp': otp, 'role': role, 'attempts': 0},
            OTP_EXPIRY
        )

        if not test_otp:
            try:
                # Send OTP (async task). The text, which contains the OTP, is
                # stashed and only its reference is enqueued: task arguments
                # reach the broker, worker logs and Sentry.
                from base import sms_templates
                otp_kind = sms_templates.otp_kind(phone_number)
                task_id = direct_sms.send_sms(
                    phone_number, sms_templates.render(otp_kind, otp=otp),
                    kind=otp_kind, values={'otp': otp}, ttl=OTP_EXPIRY,
                )
                direct_sms.count_otp_sent(phone_number)
                logger.info(f"OTP sent to {phone_number[:5]}***, task_id: {task_id}")
            except Exception as e:
                logger.error(f"Failed to queue OTP send task: {str(e)}")
                return error_response(
                    code="AUTH_OTP_REQUEST",
                    message="Unable to send OTP at this moment",
                    field="otp",
                    issue="SMS gateway error",
                    status=status.HTTP_503_SERVICE_UNAVAILABLE
                )

        return success_response(
            data={
                'message': "OTP sent successfully",
                'task_id': str(task_id),
                'expires_in': OTP_EXPIRY,
            },
            status_code=status.HTTP_200_OK,
        )
    
    except Exception as e:
        logger.error(f"Unexpected error in request_otp: {str(e)}")
        return error_response(
            code="AUTH_INTERNAL_ERROR",
            message="An unexpected error occurred",
            field="general",
            issue=str(e),
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )
def _consume_otp(phone_number, otp):
    """Check `otp` for `phone_number` and spend it: (role, None) or (None, error).

    The one place an SMS code is checked, shared by the OTP sign-in and the
    phone-proof step of email sign-up, so both have the same expiry, the same
    per-code attempt counter and the same single use.
    """
    # Get OTP data from cache
    cache_key = f'otp_role_{phone_number}'
    cache_data = cache.get(cache_key, {})
    role = cache_data.get('role', 'rider')
    sent_otp = cache_data.get('otp', None)
    attempts = cache_data.get('attempts', 0)
    
    # Check if OTP has expired
    if sent_otp is None:
        logger.warning(f"OTP expired or not found for: {phone_number[:5]}***")
        return None, error_response(
            code='AUTH_OTP_EXPIRED',
            message='OTP has expired',
            field='otp',
            issue='OTP not found or expired',
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # Check attempt limit
    if attempts >= MAX_OTP_ATTEMPTS:
        logger.warning(f"Too many login attempts for: {phone_number[:5]}***")
        return None, error_response(
            code='AUTH_TOO_MANY_ATTEMPTS',
            message="Too many failed attempts. Please request a new OTP.",
            field='otp',
            issue='Maximum login attempts exceeded',
            status=status.HTTP_429_TOO_MANY_REQUESTS
        )
    
    # Verify OTP
    if otp != sent_otp:
        cache_data['attempts'] = attempts + 1
        cache.set(cache_key, cache_data, OTP_EXPIRY)
        logger.warning(f"Invalid OTP attempt ({attempts + 1}/{MAX_OTP_ATTEMPTS}) for: {phone_number[:5]}***")
        return None, error_response(
            code="AUTH_INVALID_OTP",
            message='OTP is incorrect',
            field='otp',
            issue='Provided OTP does not match',
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # Spent: a code is good for one sign-in or one phone proof, not both.
    cache.delete(cache_key)
    return role, None



def _account_not_found(phone_number, role, *, issue_proof):
    """404 AUTH_ACCOUNT_NOT_FOUND for `intent: 'sign_in'` on a number with no account.

    The usual error shape, plus `data.phone_proof` when `issue_proof` (only after a valid
    SMS code was spent) so the app finishes sign-up without a second SMS. A role nobody
    may self-serve gets the wrong-code shape and never a proof.
    """
    from . import phone_proof
    logger.info('login_no_account intent=sign_in phone=%s***', phone_number[:5])
    if role not in SELF_SERVICE_ROLES:
        return error_response(
            code="AUTH_INVALID_OTP", message='OTP is incorrect', field='otp',
            issue='Provided OTP does not match', status=status.HTTP_400_BAD_REQUEST,
        )
    body = {
        'status': 'error',
        'error': {
            'code': 'AUTH_ACCOUNT_NOT_FOUND',
            'message': 'There is no account for this number yet. Create one to continue.',
            'details': {'field': 'phone_number', 'issue': 'No account for this number'},
        },
    }
    if issue_proof:
        body['data'] = {
            'phone_proof': phone_proof.issue(phone_number, role),
            'expires_in': phone_proof.ttl_seconds(),
        }
    return Response(body, status=status.HTTP_404_NOT_FOUND)


@api_view(['POST'])
@throttle_classes([OtpVerifyThrottle])
def login(request):
    """
    Authenticate user with OTP.

    Rate limit (per phone_number): 10 verify attempts per hour. The
    existing per-OTP attempt counter (MAX_OTP_ATTEMPTS) only caps brute
    force against a single issued OTP; this throttle bounds the attack
    across multiple OTP issues.
    
    Expected request data:
    {
        "phone_number": str (E.164 format, required),
        "otp": str (required),
        "device_token": str (optional)
    }

    Note: an optional `password` field used to be accepted on the very
    first login for a phone and silently `set_password()`-ed onto the
    user. That dual-factor was never actually enforced anywhere later
    (no password-login flow exists), it could be used to clobber a
    chosen password by an attacker who briefly knew an OTP, and it had
    no rotation path. The field is now ignored.
    """
    try:
        # Validate required fields first
        phone_number = request.data.get('phone_number', None)
        otp = request.data.get('otp', None)
        device_token = request.data.get('device_token', None)
        
        if phone_number is None:
            logger.warning("Login attempt without phone number")
            return error_response(
                code='AUTH_PHONE_REQUIRED',
                message='Phone number is required',
                field='phone_number',
                issue='Missing required field',
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # `intent` (optional): what the person chose on the app's screen.
        #   absent     -- old apps: sign in, or create the account on first use (unchanged).
        #   'sign_in'  -- never create. An unknown number gets AUTH_ACCOUNT_NOT_FOUND plus a
        #                 fresh phone proof, so the app can move into sign-up without a second
        #                 SMS. Saying "no account" here leaks nothing: the caller has just
        #                 proved they hold the number.
        #   'sign_up'  -- create on first use, as the old default does.
        intent = request.data.get('intent') or None
        if intent not in (None, 'sign_in', 'sign_up'):
            return error_response(
                code='AUTH_INVALID_INTENT',
                message="intent must be 'sign_in' or 'sign_up'",
                field='intent', issue='Unknown intent',
                status=status.HTTP_400_BAD_REQUEST,
            )

        # `phone_proof` (optional) stands in for `otp`: a single-use proof from
        # /auth/otp/verify/ or from an AUTH_ACCOUNT_NOT_FOUND answer, bound to this number and
        # to `role`. It is checked and spent here, so one SMS code still buys one sign-in.
        proof = request.data.get('phone_proof') or None
        if proof is not None:
            from . import phone_proof
            role = request.data.get('role')
            if role not in SELF_SERVICE_ROLES:
                return error_response(
                    code='AUTH_INVALID_ROLE',
                    message=f'Role must be one of {SELF_SERVICE_ROLES}',
                    field='role', issue='Invalid role specified',
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # Sign-in with a proof never renews it: with no account the proof is left
            # unspent (the app finishes sign-up with it) and no new one is issued, so a
            # proof cannot be kept alive past its ten minutes without a fresh SMS code.
            if intent == 'sign_in' and not user_model.objects.filter(phone_number=phone_number).exists():
                return _account_not_found(phone_number, role, issue_proof=False)
            proof_error = phone_proof.redeem(proof, phone_number, role)
            if proof_error is not None:
                from .registration_views import _PROOF_MESSAGES
                logger.warning('login_refused reason=phone_proof code=%s', proof_error)
                return error_response(
                    code=proof_error,
                    message=_PROOF_MESSAGES.get(proof_error, _PROOF_MESSAGES[phone_proof.INVALID]),
                    field='phone_proof', issue='Phone proof not accepted',
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            if otp is None:
                logger.warning(f"Login attempt without OTP for phone: {phone_number[:5]}***")
                return error_response(
                    code='AUTH_OTP_REQUIRED',
                    message='OTP is required',
                    field='otp',
                    issue='Missing required field',
                    status=status.HTTP_400_BAD_REQUEST
                )

            role, otp_error = _consume_otp(phone_number, otp)
            if otp_error is not None:
                return otp_error

        if intent == 'sign_in' and not user_model.objects.filter(phone_number=phone_number).exists():
            # Reached only after a valid SMS code was spent above: one code, one proof.
            return _account_not_found(phone_number, role, issue_proof=True)

        created = False
        try:
            with transaction.atomic():
                try:
                    user = user_model.objects.get(phone_number=phone_number)
                    # If existing user logs in as a different role, we might want to update it or reject, but let's keep it simple
                    created = False
                    # The new apps say what they are (`intent`): a driver app must not end up
                    # holding a rider's session, or the reverse. Old apps (no intent) unchanged.
                    if intent and user.role in SELF_SERVICE_ROLES and user.role != role:
                        logger.info('login_role_mismatch intent=%s', intent)
                        return error_response(
                            code='AUTH_ROLE_MISMATCH',
                            message=f'This number is registered for a {user.role} account.',
                            field='phone_number', issue='Account role differs from the app',
                            status=status.HTTP_409_CONFLICT,
                        )
                except user_model.DoesNotExist:
                    # Password not accepted — see docstring.
                    #
                    # Re-checked here rather than trusted. `role` arrives from the
                    # OTP cache, which is a different request, and this is the
                    # line that actually mints the account. Defence in depth: if
                    # a privileged role ever reaches this point -- a stale cache
                    # entry written before the guard, a future code path, an
                    # operator error -- it is refused rather than granted.
                    if role not in SELF_SERVICE_ROLES:
                        logger.error(
                            'refusing to create a user with non-self-service '
                            'role %r', role,
                        )
                        return error_response(
                            code="AUTH_INVALID_ROLE",
                            message=f'Role must be one of {SELF_SERVICE_ROLES}',
                            field='role',
                            issue='Invalid role specified',
                            status=status.HTTP_400_BAD_REQUEST
                        )
                    user = user_model.objects.create_user(
                        phone_number=phone_number,
                        role=role,
                    )
                    created = True
                
                if created:
                    # Set up new user
                    logger.info(f"New user created with phone: {phone_number[:5]}***")
                    
                    # Create user profile based on role
                    if role == 'rider':
                        rider = Rider.objects.create(user_id=user)
                        rider.save()
                        logger.info(f"Rider profile created for user: {user.id}")
                    elif role == 'driver':
                        driver_profile = Driver.objects.create(user_id=user)
                        driver_profile.save()
                        logger.info(f"Driver profile created for user: {user.id}")
                    elif role == 'admin':
                        logger.info(f"Admin user created: {user.id}")
                    else:
                        logger.error(f"Invalid role during user creation: {role}")
                        raise ValueError(f"Invalid role: {role}")
                else:
                    logger.info(f"Existing user authenticated: {phone_number[:5]}***")
        
        except IntegrityError as e:
            logger.error(f"IntegrityError during login: {str(e)}")
            return error_response(
                code='AUTH_PROFILE_ERROR',
                message='User profile creation failed',
                field='profile',
                issue=f'Database integrity error: {str(e)}',
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        except Exception as e:
            logger.error(f"Error during user creation or profile setup: {str(e)}")
            # Try to retrieve existing user
            try:
                user = user_model.objects.get(phone_number=phone_number)
                logger.info(f"Retrieved existing user after error: {phone_number[:5]}***")
            except user_model.DoesNotExist:
                logger.error(f"User does not exist after failed creation: {phone_number[:5]}***")
                return error_response(
                    code='AUTH_USER_NOT_FOUND',
                    message='User could not be retrieved',
                    field='user',
                    issue='User not found in database',
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR
                )
        
        # An operator may not authenticate through the SMS-OTP path.
        #
        # This endpoint exchanges an SMS code for a token with no password and no
        # second factor. If an operator could use it, every MFA control would be
        # bypassable by anyone able to receive that operator's SMS -- one SIM swap,
        # or one SS7 intercept, and the payout queue is open. It would also make the
        # console's second factor pointless, since the API token is the stronger
        # credential of the two.
        #
        # Operators sign in at /api/v1/auth/admin/login/ with a password and a TOTP
        # code, or at the console form. Riders and drivers are unaffected.
        #
        # Refused with the ordinary invalid-OTP shape rather than a distinctive
        # message, so this does not become a way to discover which phone numbers
        # belong to operators.
        from base.permissions import is_operator as _is_operator
        if _is_operator(user):
            logger.warning(
                'sms_login_refused_for_operator user_id=%s', user.id)
            return error_response(
                code="AUTH_INVALID_OTP",
                message='OTP is incorrect',
                field='otp',
                issue='Provided OTP does not match',
                status=status.HTTP_400_BAD_REQUEST
            )

        # After the operator check, so an operator's number still gets only the
        # generic refusal. A deactivated account cannot sign itself back in by SMS: deactivation
        # revokes its refresh tokens (session_revocation), and this is the door
        # that would otherwise hand out new ones (AUDIT 27.78, Low 3).
        if not user.is_active:
            logger.warning('sms_login_refused_inactive user_id=%s', user.id)
            return error_response(
                code='AUTH_ACCOUNT_INACTIVE',
                message='This account is not active. Contact support.',
                field='phone_number',
                issue='The account is deactivated',
                status=status.HTTP_403_FORBIDDEN,
            )

        # Register this device for push, if the client had a token to give.
        #
        # This used to be `user.fcm_token = device_token; user.save()`, which had
        # two defects on the most-travelled path in the product.
        #
        # 1. `device_token` is optional and defaults to None, so ANY login without
        #    one wiped the stored token. The driver app omits the key whenever
        #    FCM is unavailable -- no Play Services, permission not yet granted,
        #    no network at launch, Firebase not configured -- all of which are
        #    documented, survivable states in its own PushService. A driver who
        #    hit one of them and logged in lost push until they happened to log
        #    in again with a working token, and nothing reported it. Push is the
        #    fallback channel for ride offers when the socket is down, so the
        #    failure is invisible until a driver misses rides in the background.
        #
        # 2. A bare `save()` writes every column from the in-memory instance.
        #    On the error path above, `user` is re-fetched after a failed create,
        #    so it can be stale -- and a full-row write from a stale instance is
        #    exactly the defect that cancelled trips a driver had already
        #    accepted. Narrow write instead.
        #
        # Deliberately not fatal: a login must not fail because a push
        # registration could not be stored. Push is redundant to the WebSocket.
        if device_token:
            try:
                user.fcm_token = device_token
                user.save(update_fields=['fcm_token'])
            except Exception as exc:  # noqa: BLE001
                # No token in the log line: it is a device credential, and
                # anyone holding one can push to that device.
                logger.error(
                    'push registration failed for user %s: %s', user.id, exc,
                )

        # Generate tokens
        try:
            access_token = AccessToken.for_user(user)
            refresh_token = RefreshToken.for_user(user)
        except Exception as e:
            logger.error(f"Error generating tokens for user {user.id}: {str(e)}")
            return error_response(
                code='AUTH_TOKEN_GENERATION_FAILED',
                message='Failed to generate authentication tokens',
                field='tokens',
                issue='Token generation error',
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        
        # Serialize user data
        user_serializer = UserModelSerializer(user)
        
        logger.info(f"Login successful for: {phone_number[:5]}***")
        return success_response(
            data={
                'token': str(access_token),
                'refresh_token': str(refresh_token),
                'user': user_serializer.data,
                # True when this request made the account: the apps go to profile setup or
                # onboarding instead of home.
                'created': bool(created),
            },
            status_code=status.HTTP_200_OK
        )
    
    except Exception as e:
        logger.error(f"Unexpected error in login: {str(e)}")
        return error_response(
            code='AUTH_INTERNAL_ERROR',
            message='An unexpected error occurred',
            field='general',
            issue=str(e),
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )
@api_view(['POST'])
@throttle_classes([OtpVerifyThrottle])
def verify_phone(request):
    """Prove a phone number with its SMS code, without signing in (AUDIT 27.78, H4).

    The first half of email sign-up. `/auth/email/register/` requires the
    returned `phone_proof`, so an account can no longer be registered on a
    number the registrant cannot receive SMS on.

    Same code, same rules as the OTP sign-in: the code comes from `/auth/otp/`
    (QA test phones keep their fixed codes), is checked by `_consume_otp` with
    its expiry and attempt counter, is spent on success, and the per-phone
    `otp_verify` throttle applies. It creates no account and its answer is the
    same whether the number is registered or not.

    Expected: {"phone_number": str, "otp": str}
    Returns:  {"phone_proof": str, "expires_in": int}
    """
    from . import phone_proof

    phone_number = request.data.get('phone_number')
    otp = request.data.get('otp')
    if not phone_number or not isinstance(phone_number, str):
        return error_response(
            code='AUTH_PHONE_REQUIRED', message='Phone number is required',
            field='phone_number', issue='Missing required field',
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not otp:
        return error_response(
            code='AUTH_OTP_REQUIRED', message='OTP is required',
            field='otp', issue='Missing required field',
            status=status.HTTP_400_BAD_REQUEST,
        )
    role, otp_error = _consume_otp(phone_number, str(otp).strip())
    if otp_error is not None:
        return otp_error
    if role not in SELF_SERVICE_ROLES:
        # A proof is only ever for a role that may be self-served.
        return error_response(
            code='AUTH_INVALID_ROLE', message=f'Role must be one of {SELF_SERVICE_ROLES}',
            field='role', issue='Invalid role specified',
            status=status.HTTP_400_BAD_REQUEST,
        )
    logger.info('phone_verified_for_signup phone=%s*** role=%s', phone_number[:5], role)
    return success_response(
        data={
            'phone_proof': phone_proof.issue(phone_number, role),
            'expires_in': phone_proof.ttl_seconds(),
        },
        status_code=status.HTTP_200_OK,
    )


def _unverified_jti(token):
    """The jti of a token whose signature redeem_unanswered already checked."""
    from rest_framework_simplejwt.state import token_backend
    return token_backend.decode(token, verify=False)['jti']


@api_view(['POST'])
def refresh(request):
    """
    Refresh access token using refresh token.
    
    Expected request data:
    {
        "refresh_token": str (required)
    }
    """
    try:
        refresh_token = request.data.get('refresh_token', None)
        
        if refresh_token is None:
            logger.warning("Token refresh attempt without refresh token")
            return error_response(
                code='AUTH_REFRESH_TOKEN_MISSING',
                message='Refresh token is required',
                field='refresh_token',
                issue='Refresh token not provided',
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            try:
                old_refresh = RefreshToken(refresh_token)
            except TokenError:
                # Blacklisted by an earlier rotation whose answer the app never
                # saved (killed or timed out mid-refresh)? See refresh_replay.
                user_id = redeem_unanswered(refresh_token)
                if user_id is None:
                    raise
                old_refresh = None
                old_jti = _unverified_jti(refresh_token)
            else:
                # Capture the user id BEFORE blacklisting (the blacklist call
                # may invalidate the in-memory object).
                user_id = old_refresh['user_id']
                old_jti = old_refresh['jti']

            # Rotation: blacklist the just-used refresh token so it cannot
            # be redeemed twice. Combined with ROTATE_REFRESH_TOKENS +
            # BLACKLIST_AFTER_ROTATION in settings, this makes a stolen
            # refresh token single-use.
            try:
                if old_refresh is not None:
                    _, created = old_refresh.blacklist()
                    if not created:
                        # A parallel refresh (or a replay) used it first:
                        # never mint a second live chain (review, round 9).
                        raise TokenError('Token is blacklisted')
            except AttributeError:
                # token_blacklist app not installed — log loudly so we
                # notice the rotation isn't actually in effect.
                logger.error(
                    "Refresh-token rotation requested but token_blacklist "
                    "is not installed."
                )

            # A DEACTIVATED ACCOUNT GETS NO NEW TOKENS (AUDIT 27.78, Low 3).
            # This used to mint a pair for any user id in a valid token, so a
            # suspended driver or a removed operator kept a working session for
            # the refresh token's 14 days. The presented token is already
            # blacklisted above, so it cannot be retried either.
            user = user_model.objects.filter(pk=user_id).first()
            if user is None or not user.is_active:
                logger.warning('refresh_refused reason=inactive user_id=%s', user_id)
                return error_response(
                    code='AUTH_ACCOUNT_INACTIVE',
                    message='This account is not active.',
                    field='refresh_token',
                    issue='The account this token belongs to is deactivated',
                    status=status.HTTP_401_UNAUTHORIZED,
                )

            # Mint a fresh refresh + access token pair for the same user.
            new_refresh_obj = RefreshToken.for_user(user)
            new_refresh_token = str(new_refresh_obj)
            new_access_token = str(new_refresh_obj.access_token)
            remember_successor(old_jti, new_refresh_obj['jti'])

            logger.info(f"Token refreshed and rotated for user {user_id}")
            return success_response(
                data={
                    'token': new_access_token,
                    'refresh_token': new_refresh_token,
                },
                status_code=status.HTTP_200_OK
            )
        
        except InvalidToken as e:
            logger.warning(f"Invalid refresh token: {str(e)}")
            return error_response(
                code='AUTH_INVALID_REFRESH_TOKEN',
                message='Refresh token is invalid',
                field='refresh_token',
                issue='The provided refresh token is invalid or malformed',
                status=status.HTTP_400_BAD_REQUEST
            )
        except TokenError as e:
            logger.warning(f"Token error during refresh: {str(e)}")
            return error_response(
                code='AUTH_TOKEN_ERROR',
                message='Token processing error',
                field='refresh_token',
                issue='An error occurred while processing the token',
                status=status.HTTP_400_BAD_REQUEST
            )
    
    except Exception as e:
        logger.error(f"Unexpected error in refresh: {str(e)}")
        return error_response(
            code='AUTH_INTERNAL_ERROR',
            message='An unexpected error occurred',
            field='general',
            issue=str(e),
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def logout(request):
    """Log out the caller by blacklisting their refresh token.

    Expected request data:
        { "refresh_token": str (required) }

    Why a logout endpoint exists at all when tokens have a TTL:
      - The access token will expire on its own in 15 min, but the
        refresh token has a 14-day life. Without a logout-side
        blacklist, a user who taps "log out" can have their stolen
        refresh token still produce new access tokens for two weeks.
      - Pairs with ROTATE_REFRESH_TOKENS + BLACKLIST_AFTER_ROTATION
        in settings to make stolen refresh tokens both single-use AND
        explicitly revocable on logout.
    """
    refresh_token = request.data.get('refresh_token')
    if not refresh_token:
        return error_response(
            code='AUTH_REFRESH_TOKEN_MISSING',
            message='Refresh token is required',
            field='refresh_token',
            issue='Provide the refresh token to blacklist',
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        token = RefreshToken(refresh_token)
        # The endpoint is authenticated, so we know who is calling. Guard
        # against a malicious caller trying to log someone else out.
        token_user_id = token.get('user_id')
        if token_user_id is not None and str(token_user_id) != str(request.user.id):
            logger.warning(
                f"Logout attempt with mismatched user_id "
                f"(caller={request.user.id}, token={token_user_id})"
            )
            return error_response(
                code='AUTH_TOKEN_MISMATCH',
                message='Refresh token does not belong to this user',
                field='refresh_token',
                issue='Authenticated user does not own the supplied refresh token',
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            token.blacklist()
        except AttributeError:
            logger.error(
                "Logout requested but token_blacklist app is not installed; "
                "refresh token cannot be revoked."
            )
            return error_response(
                code='AUTH_BLACKLIST_UNAVAILABLE',
                message='Token revocation is currently unavailable',
                field='general',
                issue='token_blacklist app not configured',
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        # Stop pushing to the device that just signed out.
        #
        # The refresh token is revoked above, but `fcm_token` was left on the
        # row -- so dispatch kept addressing ride offers to that handset. The
        # consequences are concrete: a driver who logs out still gets woken by
        # offers they cannot accept, and a shared or resold phone delivers one
        # driver's ride offers to whoever holds it next. The token is a device
        # credential, and a session that has ended should not leave one behind.
        #
        # Narrow write, and deliberately not fatal: a logout must succeed even
        # if this does not. The client also deletes its local token, so the
        # two halves are independent.
        try:
            type(request.user).objects.filter(pk=request.user.id).update(
                fcm_token=None,
            )
        except Exception as exc:  # noqa: BLE001
            # No token in the log line: anyone holding one can push to that
            # device.
            logger.error(
                'could not clear the push token at logout for user %s: %s',
                request.user.id, exc,
            )

        logger.info(f"User {request.user.id} logged out (refresh blacklisted)")
        return success_response(
            data={'message': 'Logged out'},
            status_code=status.HTTP_200_OK,
        )
    except (InvalidToken, TokenError) as e:
        if revoke_unanswered(refresh_token, request.user.id):
            # Already rotated, but its replacement never reached the phone:
            # that replacement is now revoked too, so the logout stands.
            try:
                type(request.user).objects.filter(pk=request.user.id).update(
                    fcm_token=None,
                )
            except Exception:  # noqa: BLE001
                logger.error('could not clear the push token at logout for user %s',
                             request.user.id)
            logger.info(f"User {request.user.id} logged out (rotated token, chain revoked)")
            return success_response(
                data={'message': 'Logged out'},
                status_code=status.HTTP_200_OK,
            )
        logger.warning(f"Invalid refresh token at logout: {e}")
        return error_response(
            code='AUTH_INVALID_REFRESH_TOKEN',
            message='Refresh token is invalid',
            field='refresh_token',
            issue='The provided refresh token is invalid or already revoked',
            status=status.HTTP_400_BAD_REQUEST,
        )
    except Exception as e:
        logger.error(f"Unexpected error in logout: {e}")
        return error_response(
            code='AUTH_INTERNAL_ERROR',
            message='An unexpected error occurred',
            field='general',
            issue=str(e),
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


def _truthy(value):
    return str(value).strip().lower() in ('true', '1', 'yes', 'on')


_NO_LANGUAGE = object()


def _preference(update_data, field, choices, message):
    """`(value, error)` for a UserPreference `field`, popped out of `update_data` (2026-11-06).

    `_NO_LANGUAGE` when the key was not sent; None clears it. Only `choices` count.
    """
    if field not in update_data:
        return _NO_LANGUAGE, None
    value = update_data.pop(field)
    if isinstance(value, list):
        value = value[0] if value else None
    value = (str(value).strip().lower() or None) if value is not None else None
    if value is not None and value not in dict(choices):
        return _NO_LANGUAGE, message
    return value, None


def _preferred_language(update_data):
    from .models import UserPreference

    return _preference(update_data, 'preferred_language', UserPreference.LANGUAGE_CHOICES,
                       'preferred_language must be en, te, hi or es.')


def _preferred_theme(update_data):
    from .models import UserPreference

    return _preference(update_data, 'preferred_theme', UserPreference.THEME_CHOICES,
                       'preferred_theme must be light, dark or auto.')


def _save_preference(user, **values):
    from .models import UserPreference

    UserPreference.objects.update_or_create(user=user, defaults=values)
    if hasattr(user, '_state') and 'preference' in getattr(user._state, 'fields_cache', {}):
        del user._state.fields_cache['preference']


def _save_preferred_language(user, value):
    _save_preference(user, preferred_language=value)


def _home_city(user, update_data):
    """The rider's or driver's chosen city, popped out of `update_data`.

    The app sends `home_city` as a city code from app-config `cities[]` (e.g. `IN-TG-HYD`). It sets
    `Rider.home_city` (R6) or `Driver.home_city`, the anchor for operator scope: a driver with no
    home city is invisible to every city-scoped operator, so their KYC could never be approved by
    the city's own team (found by the QA payout run, AUDIT 27.76). Only a live city counts.

    A driver chooses it during onboarding, until approved. After approval the city decides which
    operations team is responsible for them, so a move goes through Support, not the driver.

    Returns (node, error): node None and error None means nothing was sent (or the account is
    neither), so nothing changes.
    """
    if 'home_city' not in update_data:
        return None, None
    code = str(update_data.pop('home_city') or '').strip()
    role = getattr(user, 'role', None)
    if role not in ('rider', 'driver') or not code:
        return None, None
    if role == 'driver':
        from servers.driver.models import Driver

        driver = Driver.objects.filter(user_id=user).only('approved').first()
        if driver is not None and driver.approved:
            return None, 'Your city can be changed by support once you are approved.'
    from servers.admin_access.models import ACTIVE, CITY, GeoNode

    node = GeoNode.objects.filter(code=code, kind=CITY, status=ACTIVE).first()
    if node is None:
        return None, 'Choose one of the cities we serve.'
    return node, None


def _save_home_city(user, node):
    if getattr(user, 'role', None) == 'driver':
        from servers.driver.models import Driver

        Driver.objects.filter(user_id=user, approved=False).update(home_city=node)
    else:
        Rider.objects.filter(user_id=user).update(home_city=node)


def _driver_name_error(user, update_data):
    """A driver must give a real name when they complete their profile.

    Owner ruling (AUDIT 27.62, D7): the name is required at sign-up. A driver
    account is created by the OTP login with no name, and the profile is
    completed by this endpoint, so the rule is applied here and only to a
    driver:

    - a request that sends a NEW `full_name` must send a valid one
      (`is_valid_driver_name`, the rule the driver app applies: 2+ characters,
      letters, spaces and . ' - only); and
    - a driver who is completing their profile now (`is_updated` going from
      false to true) must end up with a valid name, sent or already stored.

    Existing drivers' other saves are untouched: a request that does not
    change `full_name` (not sent, or sent back exactly as stored) and does not
    complete the profile is never checked, so an account that predates the
    rule can still save unrelated changes.
    Returns the message for a 400, or None.
    """
    if getattr(user, 'role', None) != 'driver':
        return None
    completing = (
        'is_updated' in update_data
        and _truthy(update_data.get('is_updated'))
        and not user.is_updated
    )
    if 'full_name' in update_data:
        sent = update_data.get('full_name')
        unchanged = (sent or '').strip() == (user.full_name or '').strip()
        if (completing or not unchanged) and not is_valid_driver_name(sent):
            return 'Enter your full name.'
        return None
    if completing and not has_valid_driver_name(user):
        return 'Enter your full name.'
    return None


@api_view(['PATCH'])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser, JSONParser])
def update_user(request):
    """
    Update authenticated user information.
    
    Supports both JSON and multipart form data.
    File uploads are delegated to Django storage.
    
    Expected request data (any/all fields are optional):
    {
        "full_name": str,
        "email": str,
        "gender": str,
        "dob": str (YYYY-MM-DD),
        "house_no": str,
        "street": str,
        "city": str,
        "zip_code": str,
        "emergency_contact": str,
        "home_city": str (rider, or a driver before approval: a live city code from app-config),
        "avatar": file or null,
        "phone_number": str
    }
    """
    try:
        user_id = request.user.id
        
        # Retrieve user
        try:
            user = user_model.objects.get(id=user_id)
        except user_model.DoesNotExist:
            logger.error(f"User not found during update: {user_id}")
            return error_response(
                code='AUTH_USER_NOT_FOUND',
                message='User not found',
                field='user',
                issue='The authenticated user does not exist',
                status=status.HTTP_404_NOT_FOUND
            )
        
        update_data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        avatar_provided, avatar_value, avatar_error = resolve_file_input(
            request, 'avatar', kind='avatar'
        )
        if avatar_error:
            return error_response(
                code='UPLOAD_FAILED',
                message=avatar_error,
                field='avatar',
                issue=avatar_error,
                status=status.HTTP_400_BAD_REQUEST
            )
        if avatar_provided:
            update_data['avatar'] = avatar_value
        
        home_city, city_error = _home_city(user, update_data)
        if city_error:
            return error_response(
                code='AUTH_VALIDATION_ERROR',
                message=city_error,
                field='home_city',
                issue=city_error,
                status=status.HTTP_400_BAD_REQUEST
            )

        language, language_error = _preferred_language(update_data)
        if language_error:
            return error_response(
                code='AUTH_VALIDATION_ERROR',
                message=language_error,
                field='preferred_language',
                issue=language_error,
                status=status.HTTP_400_BAD_REQUEST
            )
        theme, theme_error = _preferred_theme(update_data)
        if theme_error:
            return error_response(
                code='AUTH_VALIDATION_ERROR',
                message=theme_error,
                field='preferred_theme',
                issue=theme_error,
                status=status.HTTP_400_BAD_REQUEST
            )
        if language is not _NO_LANGUAGE:
            _save_preferred_language(user, language)
        if theme is not _NO_LANGUAGE:
            _save_preference(user, preferred_theme=theme)

        name_error = _driver_name_error(user, update_data)
        if name_error:
            return error_response(
                code='AUTH_VALIDATION_ERROR',
                message=name_error,
                field='full_name',
                issue=name_error,
                status=status.HTTP_400_BAD_REQUEST
            )

        if not update_data and home_city is not None:
            _save_home_city(user, home_city)
            return success_response(UserModelSerializer(user).data, status.HTTP_200_OK)

        if not update_data and (language is not _NO_LANGUAGE or theme is not _NO_LANGUAGE):
            return success_response(UserModelSerializer(user).data, status.HTTP_200_OK)

        if not update_data:
            logger.warning(f"Update request with no data for user: {user_id}")
            return error_response(
                code='AUTH_NO_UPDATE_DATA',
                message='No update data provided',
                field='data',
                issue='Request body is empty',
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            user_serializer = UserModelSerializer(
                user,
                data=update_data,
                partial=True,
                # An avatar key must be this account's own upload.
                context={'upload_owner': request.user},
            )
            
            if not user_serializer.is_valid():
                logger.warning(f"Validation errors during user update: {user_serializer.errors}")
                return error_response(
                    code='AUTH_VALIDATION_ERROR',
                    message='Invalid update data',
                    field='user_data',
                    issue=str(user_serializer.errors),
                    status=status.HTTP_400_BAD_REQUEST
                )

            old_email = user.email
            with transaction.atomic():
                user_serializer.save()
                if home_city is not None:
                    _save_home_city(user, home_city)
                # A new address is not the one that was verified.
                if (user.email or '') != (old_email or '') and user.email_verified_at is not None:
                    user.email_verified_at = None
                    user.save(update_fields=['email_verified_at'])
            logger.info(f"User profile updated successfully: {user_id}")
            return success_response(
                user_serializer.data,
                status.HTTP_200_OK
            )
        
        except Exception as e:
            logger.error(f"Error during user data update: {str(e)}")
            return error_response(
                code='AUTH_UPDATE_ERROR',
                message='Failed to update user information',
                field='user_data',
                issue=str(e),
                status=status.HTTP_400_BAD_REQUEST
            )
    
    except Exception as e:
        logger.error(f"Unexpected error in update_user: {str(e)}")
        return error_response(
            code='AUTH_INTERNAL_ERROR',
            message='An unexpected error occurred',
            field='general',
            issue=str(e),
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_user_profile(request):
    """
    Get authenticated user information.
    """
    try:
        user_id = request.user.id
        
        # Retrieve user
        try:
            user = user_model.objects.get(id=user_id)
        except user_model.DoesNotExist:
            logger.error(f"User not found during get profile: {user_id}")
            return error_response(
                code='AUTH_USER_NOT_FOUND',
                message='User not found',
                field='user',
                issue='The authenticated user does not exist',
                status=status.HTTP_404_NOT_FOUND
            )
            
        user_serializer = UserModelSerializer(user)
        return success_response(
            user_serializer.data,
            status.HTTP_200_OK
        )
    except Exception as e:
        logger.error(f"Unexpected error in get_user_profile: {str(e)}")
        return error_response(
            code='AUTH_INTERNAL_ERROR',
            message='An unexpected error occurred',
            field='general',
            issue=str(e),
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

@api_view(['PATCH'])
@permission_classes([IsAuthenticated])
def update_bank_details(request):
    """
    Update driver's bank account details.
    """
    from servers.driver.models import DriverBankAccount
    from servers.driver.serializers import DriverBankAccountSerializer
    
    try:
        user = request.user
        if not hasattr(user, 'driver'):
            return error_response(
                code='AUTH_NOT_DRIVER',
                message='Only drivers can have bank accounts',
                field='user',
                issue='User is not a driver',
                status=status.HTTP_403_FORBIDDEN
            )
            
        driver = user.driver
        bank_account, created = DriverBankAccount.objects.get_or_create(driver=driver)
        
        serializer = DriverBankAccountSerializer(bank_account, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return success_response(
                serializer.data,
                status.HTTP_200_OK if not created else status.HTTP_201_CREATED
            )
        return error_response(
            code='AUTH_INVALID_DATA',
            message='Invalid bank details',
            field='data',
            issue=serializer.errors,
            status=status.HTTP_400_BAD_REQUEST
        )
    except Exception as e:
        logger.error(f"Unexpected error in update_bank_details: {str(e)}")
        return error_response(
            code='AUTH_INTERNAL_ERROR',
            message='An unexpected error occurred',
            field='general',
            issue=str(e),
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )
