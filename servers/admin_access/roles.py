"""The permission catalogue and the seeded roles.

PERMISSIONS ARE STRINGS, AND THE LIST IS CLOSED
-----------------------------------------------
`ALL_PERMISSIONS` is the whole vocabulary. A role carrying a permission
that is not in it is a typo that would otherwise grant nothing silently —
the worst kind of access bug, because it fails open on the next refactor
when somebody "fixes" the spelling.

`pii.view` IS A PERMISSION, NOT A ROLE PROPERTY
-----------------------------------------------
The brief says the Analyst sees no PII. Making that a boolean on the role
would mean every future role has to remember to set it. As a permission it
is simply absent, and the masking layer asks one question of every caller:
"do you hold `pii.view` here?" Safety Officers get it so they can unmask a
contact during a live incident; Analysts never do.

SUPER ADMIN IS THE ONLY GLOBAL ROLE
------------------------------------
Everything else is held somewhere: a country, a state, a city. That is what
stops an India hire quietly acquiring the USA.
"""

# --- the catalogue --------------------------------------------------------

PERMISSIONS = {
    # Reading
    'trip.read': 'View trips and their fare breakdowns',
    'rider.read': 'View rider profiles and history',
    'driver.read': 'View driver profiles and history',
    'support.read': 'View support tickets',
    'finance.read': 'View ledgers, payouts and settlements',
    'report.read': 'View dashboards and reports',
    'audit.read': 'View the admin audit log',
    # Reading the pricing configuration -- service zones and rate cards --
    # is separate from changing it (`pricing.write`) and from drawing
    # geofences (`zone.write`). A City Ops Manager, Finance and an Analyst
    # need the card that produced a quote; Support and KYC do not.
    'zone.read': 'View service zones and rate cards',
    # The Live Ops map (module 10). Two capabilities because they answer two
    # different questions: `liveops.read` shows WHERE individual drivers and
    # active trips are right now (a location, so sensitive; every session is
    # audited), `liveops.aggregate` shows only demand and supply per ~1 km
    # cell with small cells suppressed, never a position.
    'liveops.read': 'View individual driver positions and active trips on the live map',
    'liveops.aggregate': 'View the demand and supply heatmap (aggregates only, no positions)',

    # Personal data. Held separately from every read above, so a role can
    # see the work without seeing the person.
    'pii.view': 'Reveal masked personal data (each reveal is logged)',
    # Find a record by phone number in console search; results stay masked (AUDIT 18.8).
    'search.phone': 'Find riders, drivers and trips by phone number (results stay masked)',

    # Acting
    'trip.write': 'Cancel, adjust or flag a trip',
    # Operational repair of a trip that stopped looking alive. No money moves;
    # City Ops and Super Admin only (owner ruling, stale-trip actions).
    'trip.stale_resolve': 'Release a driver from a stale trip and mark stale trips reviewed',
    # Rider actions are separate capabilities (owner ruling, AUDIT 27.32).
    # `rider.write` no longer gates any rider action; it survives only for
    # creating QA test accounts (`auth_user.invite_views`), Super Admin only.
    'rider.write': 'Create rider test accounts (QA only)',
    'rider.note': 'Add internal notes to a rider',
    'rider.flag': 'Flag and unflag a rider for risk review',
    'rider.signout': 'Sign a rider out of every session',
    'rider.block': 'Block and unblock a rider (and sign them out)',
    'driver.write': 'Suspend, reinstate or amend a driver account',
    'driver.kyc': 'Approve or reject driver and vehicle documents',
    'driver.deactivate': 'Permanently deactivate a driver',
    'support.reply': 'Reply to and resolve support tickets',
    'support.refund': 'Issue a refund within the role limit',
    # Super Admin only by default: macros speak for the company to riders and
    # drivers, and the SLA policy sets what "late" means for every ticket.
    'support.macro': 'Create, edit and deactivate support macros',
    'support.sla': 'Change the support SLA policy',
    'support.dashboard': 'View the support SLA dashboard',
    'finance.payout': 'Approve and execute payout runs',
    'finance.adjust': 'Post a ledger adjustment',
    # Per-country payout rules (fee, minimum, stuck hours, schedule), always
    # through a checker. Finance and Super Admin only.
    'finance.config': 'Change a country payout settings (through a checker)',
    # Totals for a city, never a person's earnings: GMV, take rate, payouts
    # pending, reconciliation status. Held without finance.read.
    'finance.aggregate': 'See aggregate money metrics, no individual earnings',
    # CSV exports of settlements, payouts and payments: scoped and masked like
    # the screens, every export audited with its filters and row count.
    'finance.export': 'Export settlements, payouts and payments as CSV',
    'pricing.write': 'Change fare cards, multipliers and commission',
    'zone.write': 'Draw and publish zones and geofences',
    # Promotions & Incentives (module 12). Reading shows campaigns, budgets and (masked)
    # redemptions. The two write capabilities split the kinds: rider promos and rider referrals
    # are Marketing's; driver incentives and driver referrals are City Ops'. Every launch and
    # every budget increase goes through a checker.
    'promo.read': 'View promotion, incentive and referral campaigns, budgets and redemptions',
    'promo.write': 'Draft and submit rider promos and rider referral campaigns',
    'incentive.write': 'Draft and submit driver incentives and driver referral campaigns',
    # Fraud & Risk (module 13). Read is the queue, the evidence and the rules (Marketing and City
    # Ops; Finance and Analyst do not hold it). Review assigns, notes, dismisses and confirms a
    # flag within scope (City Ops and Super Admin; Marketing stays read-only). Rules changes the
    # detection thresholds, always through a checker (Super Admin only).
    'fraud.read': 'View fraud flags and detection rules (read-only)',
    'fraud.rules': 'Change fraud detection rule thresholds (through a checker)',
    'notify.send': 'Send campaigns to riders or drivers',
    # Notifications (module 11). Read is the delivery log and the templates (Support uses it to
    # answer "did the rider get the message?"); template and campaign are the two ways to
    # change what is said and to whom, each through a checker.
    'notify.read': 'View notification delivery logs, templates, campaigns and providers',
    'notify.template': 'Draft and submit notification templates (activation needs a checker)',
    'notify.campaign': 'Draft and submit promotional campaigns (sending needs a checker)',
    # Read-only door to the Safety queue (owner ruling, AUDIT 27.40): City Ops
    # may look at their own scope's incidents and signals; every write, the
    # assignee list and the SOS contact reveal stay `safety.respond`.
    'safety.read': 'View the Safety queue and incidents',
    'safety.respond': 'Act on SOS and incidents',
    # Super Admin only by default: the timers, thresholds and emergency
    # numbers that decide when an SOS escalates and what detection raises.
    'safety.config': 'Change the per-country safety timers, thresholds and numbers',
    'fraud.review': 'Assign, note, dismiss and confirm fraud flags',

    # Running the platform itself
    'admin.manage': 'Create admins, roles and assignments',
    'platform.settings': 'Cities, feature flags, app versions',
    # Platform Settings & Integrations (module 15). `platform.settings` stays the WRITE capability
    # (launch a city, change a flag, an app version, a notice, a setting; Super Admin only).
    # Read is separate so City Ops can see the Markets readiness and notices for their own
    # scope; pausing a city in an emergency is a separate capability, still through a checker.
    'platform.read': 'View markets, readiness, feature flags, app versions, notices and settings',
    'platform.city_pause': 'Request that a live city is paused (a checker approves)',
    'platform.integrations.read': 'View the integrations status page (no secrets)',
    'approval.check': 'Act as the second approver on a maker-checker request',
    # Super Admin only: handles data export and erasure requests (erasure needs a checker).
    'privacy.manage': 'Handle rider and driver data export and erasure requests',
    # Fleet model (11 Dec): staff hold these at a place; a partner's fleet_manager holds them for one fleet.
    'fleet.read': 'View fleet owners, fleet cars, engagements, shifts and handover photos',
    'fleet.manage': 'Create fleet owners, cars, engagements and shifts; close shifts; fleet switch',
    'fleet.cash_confirm': 'Confirm the cash a fleet driver handed over at the end of a shift',
}

ALL_PERMISSIONS = frozenset(PERMISSIONS)

#: The role code that may only ever be held at Global.
SUPER_ADMIN = 'super_admin'

#: How many active Super Admins the platform must keep. A floor that
#: demotion is blocked from crossing -- NOT a requirement to fill
#: immediately, so a fresh environment is not forced to promote a test
#: account to reach it.
MIN_SUPER_ADMINS = 2

#: Roles held for ONE fleet owner (AdminAssignment.fleet_owner), never for a place.
FLEET_SCOPED_ROLES = frozenset({'fleet_manager'})
#: The most a fleet-scoped assignment can ever grant, whatever its role row says.
FLEET_PARTNER_PERMISSIONS = frozenset({'fleet.read', 'fleet.cash_confirm'})


# --- the seeded roles ------------------------------------------------------

ROLE_TEMPLATES = [
    {
        'code': SUPER_ADMIN,
        'name': 'Super Admin',
        'description': 'Everything, everywhere. Manages admins and roles. '
                       'Held only at Global, and only by named individuals.',
        'is_global_only': True,
        'permissions': sorted(ALL_PERMISSIONS),
    },
    {
        'code': 'city_ops_manager',
        'name': 'City Ops Manager',
        'description': 'Runs live operations for their scope: drivers, '
                       'zones, incentives. Proposes pricing; cannot publish it.',
        'permissions': [
            'search.phone',
            'trip.read', 'trip.write', 'trip.stale_resolve', 'rider.read', 'driver.read',
            'driver.write', 'support.read', 'report.read', 'zone.read',
            'zone.write', 'pii.view',
            # Driver incentives and driver referrals (module 12); rider promos are Marketing's.
            'promo.read', 'incentive.write', 'fraud.read', 'fraud.review',
            # Drafts and submits commission and fare-card changes; a different
            # admin must approve (pricing.change is always a checker).
            'pricing.write',
            'rider.note', 'rider.flag', 'rider.signout', 'rider.block',
            # Read-only Safety queue within scope; no write, no reveal.
            'safety.read',
            # SLA numbers for their own country, through a checker.
            'support.sla', 'support.dashboard',
            # Aggregate money on the Command Centre, no individual earnings.
            'finance.aggregate',
            # The live map: drivers, trips and alerts in their own scope.
            'liveops.read',
            # Delivery logs and templates in their own scope, read-only (module 11).
            'notify.read',
            # Markets readiness and notices for their own scope; may ask for a pause of their own
            # city (a checker approves), never a launch (module 15).
            'platform.read', 'platform.city_pause',
            # The audit trail of what was done in their own scope, read-only (module 15).
            'audit.read',
            # Fleet shifts in their scope; confirms the cash a driver handed over (owner, 12 Dec).
            'fleet.read', 'fleet.cash_confirm',
        ],
    },
    {
        'code': 'support_agent',
        'name': 'Support Agent',
        'description': 'Handles tickets and issues refunds up to the '
                       'configured limit. Sees masked contact details.',
        'permissions': [
            'search.phone',
            'trip.read', 'rider.read', 'driver.read',
            'support.read', 'support.reply', 'support.refund',
            'rider.note', 'rider.flag', 'rider.signout',
            # "Did the rider get the message?" (module 11): read-only delivery log.
            'notify.read',
        ],
    },
    {
        'code': 'support_lead',
        'name': 'Support Lead',
        'description': 'Leads the support desk: tickets, refunds up to the '
                       'limit, saved replies and the SLA dashboard. Same '
                       'scope rules as every role; assigned by people.',
        'permissions': [
            'search.phone',
            'trip.read', 'rider.read', 'driver.read',
            'support.read', 'support.reply', 'support.refund',
            'support.macro', 'support.dashboard',
            'rider.note', 'rider.flag', 'rider.signout',
            'notify.read',
        ],
    },
    {
        'code': 'safety_officer',
        'name': 'Safety Officer',
        'description': 'SOS queue, incidents and emergency actions. May '
                       'unmask a contact during a live incident.',
        'permissions': [
            'search.phone',
            'trip.read', 'rider.read', 'driver.read', 'driver.write',
            'safety.respond', 'safety.read', 'support.read',
            'rider.note', 'rider.flag', 'rider.signout', 'rider.block',
            # The one role that must be able to reach a person immediately.
            'pii.view',
            # Sees where the drivers and trips around an incident are.
            'liveops.read',
        ],
    },
    {
        'code': 'kyc_verifier',
        'name': 'KYC Verifier',
        'description': 'Reviews driver and vehicle documents. Sees identity '
                       'documents, which is the job, and nothing else: no '
                       'trips, and only drivers still in KYC.',
        # NO `trip.read` (owner, QA survey 2026-10-28: "KYC sees only KYC
        # queues"). Holding `driver.kyc` without `driver.write` or
        # `trip.read` is what `driver.admin_views.kyc_only` keys on to
        # narrow the driver list to drivers still in KYC.
        'permissions': [
            'search.phone',
            'driver.read', 'driver.kyc', 'pii.view',
        ],
    },
    {
        'code': 'finance',
        'name': 'Finance',
        'description': 'Payouts, settlements, ledgers, refunds above the '
                       'support limit, invoices and reconciliation.',
        'permissions': [
            'search.phone',
            'trip.read', 'driver.read', 'rider.read', 'support.read',
            'finance.read', 'finance.payout', 'finance.adjust', 'finance.export',
            'finance.config', 'finance.aggregate',
            'support.refund', 'report.read', 'zone.read', 'pii.view',
            'rider.note',
            # Budgets and spend, read-only (module 12).
            'promo.read',
            # Second approver on finance requests only: a checker also needs the
            # action's own capability (approvals.actions), owner 2026-11-04.
            'approval.check',
            # Fleet shifts in their scope; confirms the cash a driver handed over (owner, 12 Dec).
            'fleet.read', 'fleet.cash_confirm',
        ],
    },
    {
        'code': 'marketing',
        'name': 'Marketing',
        'description': 'Promotions, coupons, referrals and rider '
                       'communications. No access to individuals.',
        'permissions': [
            'promo.read', 'promo.write', 'fraud.read', 'notify.send', 'report.read',
            # Demand and supply cells only; never an individual position.
            'liveops.aggregate',
            # Templates and campaigns, each through a checker (module 11).
            'notify.read', 'notify.template', 'notify.campaign',
        ],
    },
    {
        'code': 'fleet_manager',
        'name': 'Fleet Manager (partner)',
        'description': "A partner fleet's own staff: its cars, drivers, shifts and cash, for that "
                       'fleet only. No rider personal data and no other console section.',
        'permissions': sorted(FLEET_PARTNER_PERMISSIONS),
    },
    {
        'code': 'analyst',
        'name': 'Read-only / Analyst',
        'description': 'Dashboards and reports. Explicitly NO personal data '
                       '— `pii.view` is absent and must stay absent.',
        'permissions': [
            # No search.phone: Analyst searches by trip reference and plate only (owner, 15 Dec).
            'trip.read', 'driver.read', 'rider.read', 'report.read',
            # Reports need rate context; a rate card names no person.
            'zone.read',
            # Aggregate money only; never an individual's earnings.
            'finance.aggregate',
            # Demand and supply cells only; never an individual position.
            'liveops.aggregate',
            # Campaign budgets and aggregates, no person (module 12).
            'promo.read',
        ],
    },
]


def validate_templates():
    """Every seeded permission must exist in the catalogue.

    Called by the seed command and by a test, so a typo in a role template
    fails loudly instead of granting nothing.
    """
    problems = []
    for template in ROLE_TEMPLATES:
        unknown = set(template['permissions']) - ALL_PERMISSIONS
        if unknown:
            problems.append(f"{template['code']}: unknown {sorted(unknown)}")
    return problems
