# Transactional email inventory

Every email is a repo template (`templates/emails/<name>.html` + `.txt`, one base layout
`templates/emails/base.html`) rendered by `base/emails/render.py` and sent through
`base.auth_email.send_message`, which applies `AUTH_EMAIL_ALLOWLIST` off production, the SES
bounce suppression, the market's From address (`EMAIL_FROM_BY_COUNTRY`) and the market's legal
entity footer (`LEGAL_ENTITIES_JSON`). Words live in `base/emails/strings.py`; the template list and
fake sample data in `base/emails/catalog.py`. Transactional only: no marketing email.

**Market** (IN or US) picks the entity, support contact, currency (India whole rupees "₹1,250", USA
"$23.65"), dates (India "30 Nov 2027", USA "Nov 30, 2027", the repo's market rule) and the time zone.
It comes from the caller (trip zone, driver payout country, request country), else the account's
phone number, else India. **Language** is `UserPreference.preferred_language` (en/hi/te), else en.
India never shows a tip line; tips appear only in the USA.

**Wording (16 Dec, owner):** every email reads like a person wrote it. It opens "Hi <first name>,"
(the first word of `full_name`, never a full name, email or phone; "Hi there," without one; hi
"नमस्ते", te "నమస్కారం"), says what happened and what to do in one or two short sentences, has at most one
button, and ends with the reassurance ("Didn't ask for this? ..."). We/you, contractions, no jargon,
no blame, no capitals. Legal facts (receipt amounts and tax lines, licence, grievance and entity
footer lines, statement figures) are unchanged in meaning. The password reset's expiry comes from
`PASSWORD_RESET_TIMEOUT` ("2 hours"; minutes when it is not whole hours of at least two). The
receipt subject carries the trip date and time in its own zone ("Your SaaradhiGo receipt: 16 Dec, 3:49 PM"); its number is in the body and PDF.
`tests/test_email_templates.py` locks the greeting, the reset text and every key in en/hi/te.

**Hindi and Telugu strings (rewritten 16 Dec as everyday conversational copy) need native review
before launch; the review is on hold.** Console (staff) emails are English
only, like the console. The ride receipt body and PDF are English (a tax document); only its subject is translated.

Previews: `python manage.py render_email_samples --out <dir> [--language en|hi|te|all]` writes every
template for a sample India and US recipient. It sends nothing.

## Emails

| Email (template key) | Trigger | Recipient | Market / language | Status |
|---|---|---|---|---|
| Confirm email (`auth.verify_email`) | Registration, resend verification (`password_views`) | The user | Phone market; en/hi/te | Existing, now on the template |
| Reset password (`auth.password_reset`) | Forgot password (`password_views.forgot_password`) | The user | Phone market; en/hi/te | Existing, now on the template |
| Staff account invite (`auth.staff_invite`) | Operator invites an account (`invite_views`, `invite_super_admin`) | Invited person | Phone market; en | Existing, now on the template; inviter's phone masked to last 4 |
| Ride receipt (`ride.receipt`) | Trip completed, receipt issued (`ride/receipts.issue_receipt`) | Rider | Trip zone; en | Existing, now on the template; real plain-text part added; India tip rows removed |
| Driver fee change (`commission.increase_notice`) | Commission increase activates (`pricing/driver_notices`) | Driver | Notice country; en/hi/te | Existing via the notifications pipeline (console-approved copy, own allowlist); repo template built, not switched |
| Add payout details (`payout.missing_details`) | Weekly payout skips a driver (`payments/weekly_payout`) | Driver | Driver country; en/hi/te | Existing via the notifications pipeline; repo template built, not switched |
| Daily report (`reports.daily_summary`) | Daily, per country (`reports/daily_email`) | Ops staff | Country; en | Existing via the notifications pipeline; repo template built, not switched |
| Password changed (`security.password_changed`) | Password change, or reset of an existing password (`password_views`) | The user | Phone market; en/hi/te | New in this PR |
| Two-step sign-in reset (`security.mfa_reset`) | Admin resets an operator's MFA (`admin_access/staff_views.staff_reset_mfa`) | Operator | Phone market; en | New in this PR |
| Payout paid (`payout.withdrawal_paid`) | Withdrawal status becomes `completed` (signal, `driver/withdrawal_emails`) | Driver | Driver payout country, driver's zone; en/hi/te | New in this PR |
| Payout failed (`payout.withdrawal_failed`) | Withdrawal status becomes `failed` (same signal) | Driver | As above | New in this PR |
| KYC approved (`driver.kyc_approved`) | Driver approved (`admin_drivers.admin_approve_driver`, `admin_views.update_kyc_status_admin`) | Driver | Driver payout country; en/hi/te | New in this PR |
| KYC rejected (`driver.kyc_rejected`) | Driver rejected with a reason (`admin_views.update_kyc_status_admin`) | Driver | As above | New in this PR |
| Approval waiting (`approvals.waiting`) | Maker-checker request raised that needs a checker (`approvals/service.require_approval_or_execute`) | Every possible checker | Request country; en | New in this PR; no link (no console URL setting) |
| Driver statement (`driver.statement`) | None: there is no scheduled statement send | Driver | Driver country; en/hi/te | Template only |
| Fleet partner invite (`fleet.partner_invite`) | None: fleet has no partner-invite flow yet | Fleet partner | Partner country; en | Template only |
| Daily city ops report (`reports.city_ops_daily`) | None: only the per-country daily summary exists | City ops staff | City country; en | Template only |
| Data request / account closure done | None | The user | | Not built |
| Rider refund issued | None (refunds show on the receipt and in the app) | Rider | | Not built |
| Payout on hold, document expiring, trip cancelled by support | In-app and push only today | Driver / rider | | Not built (no email channel) |

Counts: 7 existing (4 switched to templates, 3 on the notifications pipeline), 7 new and wired,
3 template only, 3 rows not built.

All new sends run after the state change commits (`transaction.on_commit`) and never raise; no money
logic, payout state machine or permission changed.

15 Dec: rider and driver emails set Reply-To from `SUPPORT_EMAIL_BY_COUNTRY` and end "Questions? Reply to
this email or use Help in the app"; staff emails (`STAFF_KEYS`) keep the internal contact and no Reply-To.
India receipts and driver emails print "Grievance officer: <name>, <email>" from `GRIEVANCE_OFFICER_NAME`
and `GRIEVANCE_OFFICER_EMAIL`; production holds India receipts while either is blank.
