# SaaradhiGo Backend (VahanGo)

Django + Django Channels backend that powers the SaaradhiGo / VahanGo ride-hailing platform. Serves the rider Flutter app ([SaaradhiGo-mobile](../SaaradhiGo-mobile)) and the web/native clients ([SaaradhiGo-web](../SaaradhiGo-web)).

- **Branches:** `dev` deploys to QA automatically; `main` is production (see [Branches and deploys](#branches-and-deploys))
- **Base URL (QA):** `https://backend-qa-811d.up.railway.app`
- **Base URL (production target):** `https://api.saaradhigo.com` _(DNS not yet configured)_
- **API prefix:** `/api/v1/`
- **Admin:** `/admin/`

## Stack

- Python 3.12, Django 5.0, Django REST Framework, SimpleJWT
- Django Channels 4 + Daphne for WebSockets, `channels_redis` channel layer
- Celery 5 (Redis broker) for background tasks
- PostgreSQL (production) / SQLite (default local fallback)
- Redis 7 — broker, cache, channel layer, and driver spatial index
- Razorpay (payments) and RazorpayX (payouts) for India, over plain HTTPS (`requests`, no SDK); the Cashfree adapter is kept but configured nowhere by default
- AWS S3 via `django-storages` for media; AWS SNS for OTP delivery
- Firebase Admin for FCM push notifications
- Docker / Docker Compose for local dev and production

## Project structure

```
.
├── base/                       # Django project (settings, ASGI, Celery, middleware, storage)
│   ├── settings.py
│   ├── asgi.py                 # ProtocolTypeRouter: HTTP + WebSocket with JWT auth
│   ├── celery.py
│   ├── urls.py                 # /admin/, /api/v1/
│   ├── middleware.py           # ExceptionHandlingMiddleware
│   ├── storage_backends.py     # S3 storage classes
│   └── ...
├── servers/                    # Domain apps mounted under /api/v1/
│   ├── urls.py                 # auth/, rider/, driver/, ride/, payments/
│   ├── routing.py              # WebSocket routes (ws/driver/location, ws/ride/*)
│   ├── consumers.py            # DriverLocation / RideRequest / TripStatus consumers
│   ├── ws_middleware.py        # JWTAuthMiddleware for WebSockets
│   ├── redis_client.py
│   ├── auth_user/              # CustomUser, OTP, login, profile, admin
│   ├── rider/                  # favorites, nearby drivers, notifications, wallet
│   ├── driver/                 # profile, vehicles, earnings, withdrawals, admin
│   ├── ride/                   # fare estimation, trips, ratings, admin live map
│   ├── payments/               # orders, verify, webhooks, refunds, retries, gateways/
│   └── support/                # (registered later)
├── tests/                      # pytest suite (auth, ride, payments, driver, settlement, ...)
├── docker-compose.yml          # base (django + celery)
├── docker-compose.override.yml # local dev (postgres, redis, runserver)
├── docker-compose.prod.yml     # prod (daphne + redis, env from .env.prod)
├── dockerfile
├── requirements.txt
├── manage.py
├── API_Documentation_V2.md     # exhaustive REST API reference
└── WebSocket_Documentation.md  # WebSocket event flows
```

## REST API surface

Mounted under `/api/v1/` (see [base/urls.py](base/urls.py), [servers/urls.py](servers/urls.py)).

**Auth** (`/auth/`)
- `POST /otp/`, `POST /login/`, `POST /refresh/`
- `POST /update/`, `GET /profile/`
- `GET /admin/users/`

**Rider** (`/rider/`)
- Favorites: `POST /locations/`, `GET /locations/all/`, `DELETE /locations/{id}/delete/`
- `GET /nearby/`
- Notifications: `GET /notifications/`, `POST /notifications/{id}/read/`, `POST /notifications/read-all/`
- Wallet: `GET /wallet/balance/`, `POST /wallet/create-order/`, `POST /wallet/verify/`, `GET /wallet/transactions/`, `POST /wallet/payment/`

**Driver** (`/driver/`)
- Profile: `POST /driver/update/`, `GET /driver/profile/`
- Earnings: `GET /earnings/`, `GET /earnings/summary/`
- Withdrawals: `GET /withdrawals/balance/`, `POST /withdrawals/request/`, `GET /withdrawals/history/`, `GET /withdrawals/block-status/`
- Vehicles: `GET /vehicles/`, `POST /vehicles/add/`, `PATCH /vehicles/{id}/`, `DELETE /vehicles/{id}/delete/`
- Admin: `/admin/`, `/admin/{driver_id}/`, KYC + delete + vehicle details, `/admin/withdrawals/...`

**Ride** (`/ride/`)
- `POST /estimate-fare/`, `GET /ride-history/`, `GET /driver-history/`
- `GET /active/`, `GET /trip/{trip_id}/`, `GET /trip/{trip_id}/details/`, `POST /rate-trip/`
- Admin: `/admin/trips/`, `/admin/live-locations/`

**Payments** (`/payments/`)
- `POST /create-order/`, `POST /verify/`, `POST /webhook/`, `POST /payout-webhook/`
- `GET /history/`, `POST /refund/`, `POST /switch/`, `POST /retry/`, `GET /pending/`
- Admin: `/admin/payments/`, `/admin/transactions/`

Full request/response samples live in [API_Documentation_V2.md](API_Documentation_V2.md).

## WebSocket surface

Mounted at the server root (see [servers/routing.py](servers/routing.py)). All connections must include `?token=<JWT>` — auth is handled by [`JWTAuthMiddleware`](servers/ws_middleware.py).

- `ws/driver/location/?token=<JWT>&lat=<lat>&lng=<lng>` — driver online + live location + incoming ride requests
- `ws/ride/request/?token=<JWT>` — rider initiates ride, retries, receives matching events and live driver location
- `ws/ride/trip/<trip_id>/?token=<JWT>` — bidirectional trip state machine (`accept`/`reached`/`start`+OTP/`complete`/`cancel`)

Full event payloads and sequences live in [WebSocket_Documentation.md](WebSocket_Documentation.md).

## Configuration

Settings load environment variables via `python-dotenv` (see [base/settings.py](base/settings.py)). The compose files expect `.env.local` (dev) or `.env.prod`. Notable variables:

| Variable                       | Purpose                                                     |
| ------------------------------ | ----------------------------------------------------------- |
| `DJANGO_SECRET_KEY`            | Django secret                                               |
| `DEBUG_ENV`                    | `"True"` / `"False"`                                        |
| `ALLOWED_HOSTS`                | Comma-separated hosts                                       |
| `CSRF_TRUSTED_ORIGINS`         | Comma-separated trusted origins (prod)                      |
| `REDIS_URL`                    | Redis URL (defaults to `redis://redis:6379`)                |
| `DB_HOST`/`DB_NAME`/`DB_USER`/`DB_PASSWORD`/`DB_PORT` | Postgres connection (falls back to SQLite if unset) |
| `DB_SSLMODE`, `DB_SSLROOTCERT` | Postgres SSL                                                |
| `FRONTEND_URL`, `BACKEND_URL`  | App URLs used in emails / links                             |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `AWS_SNS_SENDER_ID` | AWS creds (SNS for OTP) |
| `AWS_S3_BUCKET_NAME`, `AWS_S3_REGION`, `AWS_QUERYSTRING_EXPIRE` | S3 media storage              |
| `NOTIFY_LIVE_SEND` (default `false`), `NOTIFY_TEST_RECIPIENTS` | Notifications master switch: off forces every channel to the stub; on outside production sends only to the comma-separated phones/emails listed (module 11) |
| `MSG91_AUTH_KEY`, `MSG91_WHATSAPP_NUMBER`, `MSG91_WEBHOOK_SECRET` | MSG91 (India SMS and WhatsApp) |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER`, `TWILIO_MESSAGING_SERVICE_SID` (optional) | Twilio (US SMS). Every send names `TWILIO_FROM_NUMBER` explicitly (a Messaging Service alone could pool another product's number). The first three come from SSM (`infra/scripts/secrets-to-ssm.sh`, copied from GitHub environment secrets when set) |
| `TWILIO_ALLOWED_FROM_AREA_CODES` (default `208`), `TWILIO_BLOCKED_FROM_NUMBERS` (comma list, SSM) | The from-number must be E.164 `+1` in an allowed area code and not blocked, else the send is refused and production does not start; errors never print the number |
| `SMS_DIRECT_PROVIDERS` | Direct SMS provider per market (JSON); India is always `msg91`, an unlisted market uses AWS SNS. Real US texts start only when the owner approves, by setting `{"US": "twilio"}` |
| `SES_AWS_ACCESS_KEY_ID`, `SES_AWS_SECRET_ACCESS_KEY`, `SES_AWS_REGION`, `SES_FROM_EMAIL`, `SES_CONFIGURATION_SET`, `SES_SNS_TOPIC_ARNS` | AWS SES email and its SNS delivery topic (separate from the S3/SNS-OTP credentials) |
| `NOTIFY_WEBHOOK_BASE_URL` | Public base URL Twilio signs against (behind a proxy) |
| `NOTIFY_MAX_ATTEMPTS`, `NOTIFY_BACKOFF_BASE_SECONDS`, `NOTIFY_FAILURE_RATE_THRESHOLD`, `NOTIFY_FAILURE_MIN_SAMPLE` | Dispatcher retry and provider-health tuning |
| `CASHFREE_APP_ID`, `CASHFREE_SECRET_KEY`, `CASHFREE_ENVIRONMENT` (`sandbox`\|`production`) | Cashfree payment gateway. Hosts are derived from the environment; `CASHFREE_WEBHOOK_SECRET` is optional (PG webhooks are signed with the secret key); `CASHFREE_PG_BASE_URL` / `CASHFREE_PAYOUTS_BASE_URL` are optional overrides, ignored if they name the other environment's host |
| `CASHFREE_PAYOUTS_CLIENT_ID`, `CASHFREE_PAYOUTS_CLIENT_SECRET` | Cashfree Payouts (the old `CASHFREE_PAYOUT_APP_ID` / `CASHFREE_PAYOUT_SECRET_KEY` are deprecated aliases) |
| `PAYMENT_PROVIDERS_JSON`, `PAYOUT_PROVIDERS_JSON` | Provider per country. Default `{"IN": "razorpay", "US": null}`. Names: payments `cashfree`, `razorpay`, `stripe`*; payouts `cashfree`, `razorpay` (alias `razorpayx`), `stripe_connect`* (*stub). Cashfree is selected only by naming it here. A country with no entry has no provider; `PAYMENT_GATEWAY` / `PAYOUT_GATEWAY` are legacy and have no default |
| `NOTIFY_PROVIDERS_JSON` | Notification provider per channel and country, merged over the defaults, e.g. `{"sms": {"US": "sns"}}` (sms: `msg91`, `twilio`, `sns`; push: `fcm`, `sns`; email: `ses`) |
| `SNS_LIVE_CONFIRMED` (default `false`), `SNS_AWS_ACCESS_KEY_ID`, `SNS_AWS_SECRET_ACCESS_KEY`, `SNS_AWS_REGION`, `SNS_SMS_SENDER_ID`, `SNS_PLATFORM_APPLICATION_ARN_FCM`, `SNS_PLATFORM_APPLICATION_ARN_APNS` | AWS SNS SMS and push adapters, sandbox-only: no AWS call unless `NOTIFY_LIVE_SEND` and `SNS_LIVE_CONFIRMED` are both true (owner confirms the AWS account) |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` | Razorpay payments (required). A `rzp_live_` key is refused unless `ENVIRONMENT=production`; test vs live follows the key prefix |
| `RAZORPAY_WEBHOOK_SECRET` | Secret of the dashboard webhook to `/api/v1/webhooks/razorpay/` (missing: deliveries are rejected; readiness warns) |
| `RAZORPAYX_ACCOUNT_NUMBER` | RazorpayX account that payouts debit (required for payouts; differs between test and live) |
| `RAZORPAYX_KEY_ID`, `RAZORPAYX_KEY_SECRET` | Optional; default to the `RAZORPAY_*` pair |
| `RAZORPAYX_WEBHOOK_SECRET` | Secret of the dashboard webhook to `/api/v1/webhooks/razorpayx/` |

Razorpay checks: `python manage.py razorpay_test_mode_check` (test keys only; refuses `rzp_live_`) creates a test order, signature round-trip, test contact + vpa fund account and a Rs 1 test payout, re-sends the same idempotency key and asserts no duplicate. Webhooks to subscribe: `/api/v1/webhooks/razorpay/` -> `payment.authorized`, `payment.captured`, `payment.failed`, `order.paid`, `refund.processed`, `refund.failed`; `/api/v1/webhooks/razorpayx/` -> `payout.queued`, `payout.pending`, `payout.initiated`, `payout.processed`, `payout.reversed`, `payout.failed`, `payout.rejected`.
| `TRIP_ACCEPT_TIMEOUT_SECONDS`  | Driver accept window (default `600`)                        |
| `GOOGLE_MAPS_API_KEY`          | Maps API key                                                |

Custom user model: `auth_user.customUser`. Timezone: `Asia/Kolkata`. JWT lifetimes: access 1 day, refresh 7 days.

## Running locally (Docker)

```bash
cp .env.example .env.local           # then fill in the variables above
docker compose up --build            # uses docker-compose.yml + docker-compose.override.yml
```

This brings up `django` (runserver on `0.0.0.0:8000`), `celery`, `redis`, and `db` (postgres). Migrations and `collectstatic` run automatically on container start.

Useful one-off commands:

```bash
docker compose exec django python manage.py createsuperuser
docker compose exec django python manage.py makemigrations
docker compose exec django python manage.py migrate
docker compose exec django python manage.py shell
```

## Running locally (host Python)

```bash
python -m venv .venv && . .venv/Scripts/activate    # PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
# Ensure Redis is running locally; create .env with the variables above
python manage.py migrate
python manage.py runserver 0.0.0.0:8000
# In another shell:
celery -A base worker -l INFO
```

For WebSocket support in production, the prod compose runs Daphne directly:

```bash
daphne -b 0.0.0.0 -p 8000 base.asgi:application
```

## Testing

```bash
# inside the django container or an activated venv
python manage.py test
# or, with pytest if configured:
pytest tests/
```

Existing test modules: `test_auth`, `test_rider`, `test_driver`, `test_driver_admin`, `test_driver_logic`, `test_ride`, `test_payments`, `test_payments_advanced`, `test_settlement`, `test_upload_integration`, `test_user_login`.

## Branches and deploys

- **Feature branches** (`feat/*`, `fix/*`) open a PR into `dev`. CI must pass: lint, SAST and dependency audit, the test suite, the Postgres concurrency check and the secret scan.
- **`dev` deploys to QA automatically.** Railway (QA project, services `backend` and `celery`) builds every new commit on `dev` once its GitHub checks pass ("wait for CI"). The backend runs `migrate` before the new version starts; the Celery worker waits until migrations are applied (`base/migration_gate.py`, `MIGRATION_WAIT_TIMEOUT`, default 300 s). Nobody deploys QA by hand except to redeploy a commit already on `dev`.
- **`main` is production.** It takes pull requests from `dev` only (`source branch` check), with every CI check green, merged with a merge commit. No direct pushes or force-pushes, for admins too.
- **Production deploys only from `main`, through CI, never by hand.** The `deploy` job in `.github/workflows/deploy.yml` runs only on a push to `main`, after the three validate jobs pass, and only when the repository variable `PRODUCTION_DEPLOY_ENABLED` is `true` and `AWS_DEPLOY_ROLE_ARN` is set. It applies `infra/production` (Terraform: AWS ap-south-1), builds and pushes the image, and migrates, through the GitHub OIDC role in `infra/bootstrap` (no stored AWS key). No `workflow_dispatch`, no manual Railway or console deploy, no SSH deploy, no `terraform apply` by hand.
- **Today** there is no production environment, so a merge to `main` deploys nothing.

## Related repositories

- [SaaradhiGo-mobile](../SaaradhiGo-mobile) — Flutter rider app (VahanGo)
- [SaaradhiGo-web](../SaaradhiGo-web) — Web client + branch protection rules

## The Django console is off

There is no Django sign-in, second-factor challenge, sign-out, admin site (`/admin/`) or server-rendered console page: none of those paths is routed, so each answers 404. The only public surface is the API under `/api/v1/`, the health probes (`/healthz`, `/version`) and the websockets. Emergency access is the console's break-glass account (`servers/admin_access`) and Railway / `manage.py`. `tests/test_django_console_off.py` pins every removed route to 404 (anonymous and signed-in superuser, GET and POST).

## Vendor boundary

Every third-party adapter lives in the top-level `integrations/` package (grouped by capability: `email`, `sms`, `push`, `payments`, `payouts`, `storage`). Business code in `base/` and `servers/` imports only the interfaces and registries, never a vendor SDK; `tests/test_vendor_boundary.py` (part of the normal `pytest` run, so part of CI) fails on any vendor import or vendor hostname outside `integrations/`. The only allowlisted exception is the `sentry_sdk` bootstrap in `base/settings.py`.
