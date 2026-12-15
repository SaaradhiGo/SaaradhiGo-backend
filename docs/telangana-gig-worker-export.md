# Telangana gig-worker database export

Code: `servers/driver/gig_export.py`. Command: `export_gig_workers`. Beat tasks: `driver.export_gig_workers`
(daily; writes only a period that has no file yet) and `driver.expire_gig_worker_exports` (daily retention).
Console API, `privacy.manage` at India or Global scope (Super Admin): `GET /api/v1/driver/admin/gig-worker-exports/`,
`.../<id>/download/` and `POST .../<id>/uploads/` (record a Board upload). Driver notice:
`GET|POST /api/v1/driver/gig-board-notice/`.

Owner decisions of 14 Dec 2026, each a setting in `base/settings.py` so counsel can change them:

| Setting | Default | Meaning |
|---|---|---|
| `GIG_EXPORT_STATES` | `['TG']` | states exported, by the driver's operating city |
| `GIG_EXPORT_PERIODS` | `['week', 'quarter']` | periods the daily beat writes |
| `GIG_EXPORT_FULL_IDENTIFIERS` | `False` | `True` is refused; see "Last four digits" |
| `GIG_EXPORT_REQUIRE_NOTICE` | `False` | export drivers who have not accepted the notice (s. 10 duty) |
| `GIG_BOARD_NOTICE_BLOCKS_ONLINE` | `False` | an unaccepted notice does not hold approval or going online |
| `GIG_BOARD_NOTICE_REVIEWED_LANGUAGES` | `['en']` | notice languages a native speaker has reviewed |
| `TELANGANA_EXPORT_RETENTION_MONTHS` | `24` (env) | stored files are deleted this long after their period ends; never below 24, a bad value means 24 |

## What the law asks

Act 21 of 2026 (Telangana Platform Based Gig Workers (Registration, Social Security and Welfare) Act), in force
2 June 2026 (G.O.Ms.No.7). Text read from the PRS copy of the gazette.

- s. 10(2): the database of every gig worker onboarded or registered, within 45 days of commencement.
- s. 10(3): a worker onboarded later is shared within 30 days of onboarding; changes in the number of
  workers are shared every quarter.
- s. 36(2)(a)-(b): the Board sets the manner of sharing by regulation.

Rules, G.O.Ms.No.18 of 14 Nov 2026, rule 3. Read from a secondary summary (TeamLease RegTech); the
gazette text of the Rules was not reachable on 14 Dec 2026, so re-check against it.

- Submit electronically, in machine-readable format; update the Board quarterly on additions and separations.
- The Board notifies the portal URL, the data schema and the security protocol at least 30 days before the
  deadline. Extensions: 30 working days on written request; 7 working days for a portal failure.
- Worker data named: identity and contact details, Aadhaar, bank details, operating location, e-Shram UAN,
  education, active working hours/days, and some employment information on a voluntary basis.

## No schema has been notified

The columns are our mapping of rule 3's categories onto what we hold. The file is CSV (UTF-8 with BOM so Excel shows Telugu names, header row).
Change `COLUMNS` when the Board publishes its schema.

| Column | Rule 3 category | Source |
|---|---|---|
| worker_ref | identity | `Driver.public_ref` (`D-<id>` if none); our key, not the Board's UID |
| full_name | identity | `User.full_name` |
| gender | identity | `User.gender` |
| date_of_birth | identity | `User.dob` |
| mobile_number | contact | `User.phone_number`, E.164 written as `'+91...` so a spreadsheet keeps the `+` |
| email | contact | `User.email` |
| aadhaar_last4 | Aadhaar | `Driver.aadhaar_last4`, digits only; we never store the full number |
| bank_ifsc | bank details | `DriverBankAccount.ifsc_code` |
| bank_account_last4 | bank details | last four digits only (owner, 14 Dec) |
| operating_city | operating location | the driver's home city |
| operating_state | operating location | that city's state code (`IN-TG`) |
| e_shram_uan | e-Shram UAN | not collected: always empty |
| education | education | not collected: always empty |
| active_days | active days | distinct local days with an online session in the period |
| active_hours | active hours | online hours in the period (`DriverSession`), one decimal |
| onboarded_on | s. 10(3) additions | the account's creation date |
| engagement_status | rule 3 additions and separations | active, onboarding, suspended, separating, separated (as of the run) |

Voluntary employment information is not exported.

## Last four digits

Aadhaar and bank account: the last four digits only. Every row passes a guard that refuses the file if either
column holds anything but four digits or nothing. Sending full numbers needs the Board's notified format AND
the owner's legal sign-off, then a code change: `GIG_EXPORT_FULL_IDENTIFIERS = True` alone stops the export.

## Who is in it

Drivers whose operating city (`Driver.home_city`) is in a `GIG_EXPORT_STATES` state: Telangana. Counted and
left out: no operating city (`excluded_no_city`), another Indian state (`excluded_other_state`), another
country (`excluded_not_india`), anonymised accounts (`excluded_anonymised`, DPDP erasure), seed and test
accounts (`excluded_test`). Logs and the audit row carry counts, never a row.

One rule decides "in Telangana" for the export, the notice and the onboarding item: `gig_export.in_scope`,
which walks from the city to its state node and that state's country (never the phone).

Known limit: the filter reads the driver's home city when the file is built, not where they drove in the
period. A driver who moved out of Telangana is left out of later files, including one rebuilt for an
earlier period; a driver who moved in is included with all their online time in the period.

## Driver notice

`servers/driver/gig_board_notice.py`, version `VERSION`. Sharing is a statutory duty (s. 10), so the notice
informs rather than asks: a driver is exported whether or not they accepted it, and each file's counts carry
`notice_accepted` and `notice_pending`. Text in en, hi and te; hi and te are drafts for native review and are
served only once listed in `GIG_BOARD_NOTICE_REVIEWED_LANGUAGES` (until then those drivers read English).
A Telangana driver sees it as the `gig_board_notice` item in the `personal` onboarding step; existing drivers
read `pending: true` from the notice endpoint. A new `VERSION` asks everyone again. Acceptances
(`GigBoardNoticeAcceptance`: version, language, time, `X-App-Version`, IP) are kept; erasure clears the IP.

## Cadence

Periods are ISO weeks (`2026-W51`, Monday to Sunday IST, so a new driver reaches the Board within 30 days of
onboarding, s. 10(3)) and quarters (`2026-Q4`, the rule 3 update). A week belongs to its ISO year:
`2026-W53` runs 28 Dec 2026 to 3 Jan 2027. Months (`2026-11`) can still be written by hand. The beat task
runs daily and writes each of the last five completed weeks and the last quarter whose file is missing,
so an outage of up to five weeks loses nothing; a repeat changes nothing. `--rebuild` replaces a period's
file in place, audited, but never one with a Board upload record (a submitted file is a statutory record)
or one past retention. A period that has not ended (IST) is refused; `--dry-run` may count one.

## Uploads to the Board

Ops upload the file through the Board's portal, then record it: `POST .../<id>/uploads/` with
`board_reference` (the Board's acknowledgement number), optional `uploaded_at` (ISO time with zone, after
the period, not in the future; default now) and `note` (500 characters; no personal data). Audited as
`gig_worker_export_upload_recorded`. The listing returns each export's uploads.

## Retention, encryption, erasure

A stored file is deleted `TELANGANA_EXPORT_RETENTION_MONTHS` (24) months after its period ends, by the daily
`driver.expire_gig_worker_exports`; a row is marked only after its file is deleted, and one failure is
logged and retried the next day without stopping the others. The row keeps its counts, hash, audit trail and upload records, and its
download answers 410. An expired period is never rebuilt. The bucket keeps a deleted object's old version
for its noncurrent-version window (QA 30 days, production 90), then it is gone.

Files are encrypted at rest: the QA and production private buckets default to SSE-S3 (AES256,
`infra/*/data.tf`), and the export's storage also asks for `ServerSideEncryption: AES256` on every write; the
save path refuses a storage that does not (and any local disk in production).

Erasure does not rewrite a file already submitted: it is the statutory record of what was shared. It expires
with retention. The next file leaves the erased driver out.

## Not specified, or open

- The Board's schema, portal and security protocol (rule 3 says they will be notified).
- Native review of the hi and te notice text, then list them in `GIG_BOARD_NOTICE_REVIEWED_LANGUAGES`.
- Counsel's review of the notice wording; a change is a new `VERSION`.
