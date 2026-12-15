# Telangana gig-worker database export

Code: `servers/driver/gig_export.py`. Command: `export_gig_workers`. Beat task: `driver.export_gig_workers`
(daily; writes only a period that has no file yet). Download: `GET /api/v1/driver/admin/gig-worker-exports/`
and `.../<id>/download/`, `privacy.manage` at India or Global scope (Super Admin).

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
| aadhaar_last4 | Aadhaar | `Driver.aadhaar_last4`; we never store the full number |
| bank_ifsc | bank details | `DriverBankAccount.ifsc_code` |
| bank_account_last4 | bank details | last four digits only, until the schema and security protocol are notified |
| operating_city | operating location | the driver's home city |
| operating_state | operating location | that city's state code (`IN-TG`) |
| e_shram_uan | e-Shram UAN | not collected: always empty |
| education | education | not collected: always empty |
| active_days | active days | distinct local days with an online session in the period |
| active_hours | active hours | online hours in the period (`DriverSession`), one decimal |
| onboarded_on | s. 10(3) additions | the account's creation date |
| engagement_status | rule 3 additions and separations | active, onboarding, suspended, separating, separated (as of the run) |

Voluntary employment information is not exported.

## Who is in it

India drivers only: country `IN` by `driver_country_code` (home city, else phone). US and unknown-country
drivers are never written. Anonymised accounts (DPDP erasure, `auth_user.erasure`), seed drivers and test
accounts are left out and only counted. Logs and the audit row carry counts, never a row.

## Cadence

Periods are quarters (`2026-Q4`, the rule 3 update) and months (`2026-11`, for s. 10(3)). The beat task runs
daily and writes the last completed month and quarter if their file is missing; a repeat changes nothing.
`--rebuild` replaces a period's file in place, audited. A period that has not ended (IST) is refused;
`--dry-run` may count one.

## Not specified, or open

- Retention: pending owner decision.
- The Board's schema, portal and security protocol (rule 3 says they will be notified).
- Whether full Aadhaar and bank account numbers are wanted; we export the last four digits.
- Whether the database covers all India drivers or only those working in Telangana; we export all India drivers.
- s. 10(3)'s 30-day rule: a worker who joined on the 1st is in the file written on the 1st of the next month
  (up to 31 days). Sharing within 30 days needs the Board's portal or a manual upload.
- Each worker's consent and notice for sharing with the Board (launch report row T2) is not part of this change.
