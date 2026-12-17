"""The English templates module 11 ships, for the two system events it wires.

    commission.increase_notice   a commission increase is coming (drains DriverNotice)
    payout.missing_details       the weekly payout skipped you: add payout details
    trips.operator_cancelled     support cancelled a stale trip the driver never reached (rider)
    trips.operator_ended_rider   support ended a stale STARTED trip: what the rider pays (rider)
    trips.operator_ended_driver  support ended a stale STARTED trip: what the driver earns (driver)
    promotions.incentive_progress   a driver's quest moved on (driver, in_app + push)
    promotions.incentive_completed  a driver finished a quest and the reward is on its way
    promotions.referral_reward      a referral reward was earned (rider or driver)
    trips.pickup_code_reminder      support re-sent the pickup code: open the app (no code in it)
    payout.details_changed          bank or UPI changed: payouts wait 24 hours (driver, 10 Nov)
    driver.document_expiring        a licence or vehicle paper expires in 30, 7 or 1 days (driver,
                                    in_app + push, 11 Nov; `driver.remind_expiring_documents`)
    payout.reversed                 a payout was reversed by the bank and is back in the balance
                                    (driver, in_app + push, AUDIT 27.71)
    promotions.promo_available      a new offer (PROMOTIONAL: only to people who opted in, held by
                                    quiet hours; it is the template a promotions campaign sends)

The first two are TRANSACTIONAL, for India and the United States, on in_app + push + sms +
email. The rider cancellation notice is on in_app + push only (no SMS, no email).

INDIA SMS ARE DRAFTS, ON PURPOSE. An India SMS template cannot be active without its DLT
template id, sender id and flow id (the activation rule). Those come from the DLT registry and
MSG91, which only the owner's accounts can produce, so the India SMS rows are created as DRAFT
with the registration row pre-filled with the exact text to submit for DLT approval
(`registered_text`, with `{#var#}` slots) and the three ids blank. That is the rule working: the
templates go live through the console, and a checker, once the ids exist.
"""

from . import templating

COMMISSION = 'commission.increase_notice'
PAYOUT = 'payout.missing_details'
OPERATOR_CANCELLED = 'trips.operator_cancelled'
OPERATOR_ENDED_RIDER = 'trips.operator_ended_rider'
OPERATOR_ENDED_DRIVER = 'trips.operator_ended_driver'
INCENTIVE_PROGRESS = 'promotions.incentive_progress'
INCENTIVE_COMPLETED = 'promotions.incentive_completed'
REFERRAL_REWARD = 'promotions.referral_reward'
PROMO_AVAILABLE = 'promotions.promo_available'
PAYOUT_REVERSED = 'payout.reversed'
PICKUP_CODE_REMINDER = 'trips.pickup_code_reminder'
PAYOUT_DETAILS_CHANGED = 'payout.details_changed'
DOCUMENT_EXPIRING = 'driver.document_expiring'
#: 25 Nov (owner ruling): a driver's payouts are held for a named reason (in_app + push).
PAYOUT_HELD = 'payout.held'
#: 25 Nov (owner ruling): the daily report email to staff who opt in (email only).
REPORT_DAILY = 'reports.daily_summary'

_COMMISSION_VARS = ['effective_date', 'scope', 'old_rate', 'new_rate']
_COMMISSION_SAMPLE = {'effective_date': '12 November 2026', 'scope': 'Sedan in Hyderabad',
                      'old_rate': '15.00%', 'new_rate': '18.00%'}

COPY = {
    (COMMISSION, 'in_app'): dict(
        title='Driver fee change from {effective_date}',
        body='From {effective_date} the driver fee for {scope} changes from '
             '{old_rate} to {new_rate}. It applies to trips that start on or after that date.',
        variables=_COMMISSION_VARS, sample=_COMMISSION_SAMPLE),
    (COMMISSION, 'push'): dict(
        title='Driver fee change from {effective_date}',
        body='Your driver fee changes from {old_rate} to {new_rate}. Details are in the app.',
        variables=[v for v in _COMMISSION_VARS if v != 'scope'], sample=_COMMISSION_SAMPLE),
    (COMMISSION, 'email'): dict(
        subject='Your driver fee changes from {effective_date}',
        body='Hi there,\n\nFrom {effective_date} the driver fee for {scope} changes from '
             '{old_rate} to {new_rate}. It applies to trips that start on or after that date.'
             '\n\nYou can see your earnings any time in the app.\n\n'
             "Questions? Driver support is happy to help, and you'll find it in the app.\n\n"
             'SaaradhiGo',
        variables=_COMMISSION_VARS, sample=_COMMISSION_SAMPLE),
    # DLT allows two variables (TRAI, 16 Feb 2023): the new rate and the date; the rest is in the app.
    (COMMISSION, 'sms'): dict(
        body='SaaradhiGo: your driver fee changes to {new_rate} from {effective_date}. '
             'Details are in the app; contact driver support with any questions.',
        variables=['new_rate', 'effective_date'],
        sample={'new_rate': '18.00%', 'effective_date': '12 November 2026'}),

    (PAYOUT, 'in_app'): dict(
        title='Add your payout details',
        body="We could not include you in this week's payout because no payout details are on "
             'file. Add a UPI ID or bank account in the app to receive your earnings.',
        variables=[], sample={}),
    (PAYOUT, 'push'): dict(
        title='Add your payout details',
        body="You were left out of this week's payout. Add a UPI ID or bank account in the app.",
        variables=[], sample={}),
    (PAYOUT, 'email'): dict(
        subject='One quick step to get your payout',
        body="Hi there,\n\nThis week's payout went out without you because we do not have payout "
             'details for you yet. Add a UPI ID or bank account in the app and your earnings '
             'will be included in the next run.\n\nYour earnings are safe and waiting for you.'
             '\n\nSaaradhiGo',
        variables=[], sample={}),
    (PAYOUT, 'sms'): dict(
        body="SaaradhiGo: you were left out of this week's payout. Add a UPI ID or bank "
             'account in the app to receive your earnings.',
        variables=[], sample={}),

    (OPERATOR_CANCELLED, 'in_app'): dict(
        title='Your ride was cancelled',
        body='Trip {trip_id} was cancelled by SaaradhiGo support because it could not '
             'go ahead. You have not been charged. You can book again at any time.',
        variables=['trip_id'], sample={'trip_id': 'HYD-261116-K7Q4'}),
    (OPERATOR_CANCELLED, 'push'): dict(
        title='Your ride was cancelled',
        body='Trip {trip_id} was cancelled by support. You have not been charged.',
        variables=['trip_id'], sample={'trip_id': 'HYD-261116-K7Q4'}),

    (OPERATOR_ENDED_RIDER, 'in_app'): dict(
        title='Your ride was ended',
        body='Trip {trip_id} was ended by SaaradhiGo support. {charge_text}',
        variables=['trip_id', 'charge_text'],
        sample={'trip_id': 'HYD-261116-K7Q4', 'charge_text': 'You have not been charged.'}),
    (OPERATOR_ENDED_RIDER, 'push'): dict(
        title='Your ride was ended',
        body='Trip {trip_id} was ended by SaaradhiGo. {charge_text}',
        variables=['trip_id', 'charge_text'],
        sample={'trip_id': 'HYD-261116-K7Q4', 'charge_text': 'You have not been charged.'}),
    (OPERATOR_ENDED_DRIVER, 'in_app'): dict(
        title='Your trip was ended',
        body='Trip {trip_id} was ended by SaaradhiGo support. {earnings_text} You are free '
             'to take new trips.',
        variables=['trip_id', 'earnings_text'],
        sample={'trip_id': 'HYD-261116-K7Q4', 'earnings_text': 'You earn Rs. 120.00 for the distance driven.'}),
    (OPERATOR_ENDED_DRIVER, 'push'): dict(
        title='Your trip was ended',
        body='Trip {trip_id} was ended by SaaradhiGo. {earnings_text}',
        variables=['trip_id', 'earnings_text'],
        sample={'trip_id': 'HYD-261116-K7Q4', 'earnings_text': 'You earn Rs. 120.00 for the distance driven.'}),

    # Promotions & Incentives (module 12). English, India and the United States, in_app + push.
    (INCENTIVE_PROGRESS, 'in_app'): dict(
        title='{name}: {done} of {target} trips',
        body='You have completed {done} of {target} trips for {name}. Keep going.',
        variables=['name', 'done', 'target'],
        sample={'name': 'Weekend 20', 'done': '12', 'target': '20'}),
    (INCENTIVE_PROGRESS, 'push'): dict(
        title='{name}: {done} of {target} trips',
        body='{done} of {target} trips done. Keep going.',
        variables=['name', 'done', 'target'],
        sample={'name': 'Weekend 20', 'done': '12', 'target': '20'}),
    (INCENTIVE_COMPLETED, 'in_app'): dict(
        title='You completed {name}',
        body='You earned {reward} for {name}. It is added to your balance and paid out in your '
             'next weekly payout, with no driver fee.',
        variables=['name', 'reward'], sample={'name': 'Weekend 20', 'reward': 'Rs. 500.00'}),
    (INCENTIVE_COMPLETED, 'push'): dict(
        title='You completed {name}',
        body='You earned {reward}. It will be in your next weekly payout.',
        variables=['name', 'reward'], sample={'name': 'Weekend 20', 'reward': 'Rs. 500.00'}),
    (REFERRAL_REWARD, 'in_app'): dict(
        title='Referral reward earned',
        body='You earned {reward} for a referral.',
        variables=['reward'], sample={'reward': 'Rs. 100.00'}),
    (REFERRAL_REWARD, 'push'): dict(
        title='Referral reward earned',
        body='You earned {reward} for a referral.',
        variables=['reward'], sample={'reward': 'Rs. 100.00'}),
    (PAYOUT_REVERSED, 'in_app'): dict(
        title='Your payout was returned',
        body='Your bank returned your payout of {amount}. It is back in your balance. Please check '
             'your payout details in the app.',
        variables=['amount'], sample={'amount': 'Rs. 2,400.00'}),
    (PAYOUT_REVERSED, 'push'): dict(
        title='Your payout was returned',
        body='Your bank returned {amount}. It is back in your balance.',
        variables=['amount'], sample={'amount': 'Rs. 2,400.00'}),
    # Support re-sends the pickup code (AUDIT 27.74). The notice never contains the code: the
    # rider's app shows it from the rider's own trip API.
    (PICKUP_CODE_REMINDER, 'in_app'): dict(
        title='Your pickup code',
        body='Your pickup code for trip {trip_id} is on the ride screen in the app. Share it '
             'with your driver only when you get in.',
        variables=['trip_id'], sample={'trip_id': 'HYD-261116-K7Q4'}),
    (PICKUP_CODE_REMINDER, 'push'): dict(
        title='Your pickup code',
        body='Open SaaradhiGo to see your pickup code for trip {trip_id}.',
        variables=['trip_id'], sample={'trip_id': 'HYD-261116-K7Q4'}),
    (PROMO_AVAILABLE, 'in_app'): dict(
        title='A new offer for you', body='{offer}', category='promotional',
        variables=['offer'], sample={'offer': '20% off your next ride this weekend.'}),
    (PROMO_AVAILABLE, 'push'): dict(
        title='A new offer for you', body='{offer}', category='promotional',
        variables=['offer'], sample={'offer': '20% off your next ride this weekend.'}),
}

_CHANGED = dict(variables=['method'], sample={'method': 'bank account'})
COPY.update({
    (PAYOUT_DETAILS_CHANGED, 'in_app'): dict(
        title='Your payout details changed',
        body='Your {method} for payouts was changed. For your safety, payouts wait 24 hours. If you '
             'did not make this change, contact driver support now.', **_CHANGED),
    (PAYOUT_DETAILS_CHANGED, 'push'): dict(
        title='Your payout details changed',
        body='Your {method} was changed. Payouts wait 24 hours. Not you? Contact support.', **_CHANGED),
    (PAYOUT_DETAILS_CHANGED, 'sms'): dict(
        body='SaaradhiGo: your {method} for payouts was changed. Payouts wait 24 hours. If this was not '
             'you, contact driver support in the app.', **_CHANGED),
})

_HELD = dict(variables=['reason', 'until'], sample={'reason': 'a dispute', 'until': '9 Dec 2026'})
COPY.update({
    (PAYOUT_HELD, 'in_app'): dict(
        title='Your payouts are on hold',
        body='Your payouts are on hold until {until} while we complete {reason}. Your earnings are safe and '
             'are paid once it is done. Contact driver support in the app if you have questions.', **_HELD),
    (PAYOUT_HELD, 'push'): dict(
        title='Your payouts are on hold',
        body='Payouts are on hold until {until} for {reason}. Your earnings are safe.', **_HELD),
})

COPY.update({
    (REPORT_DAILY, 'email'): dict(
        subject='SaaradhiGo daily report, {date}',
        body="Hi there,\n\nHere's how yesterday, {date}, went:\n\n{summary}\n\n"
             "Want more detail? The full reports are in the console under Reports.\n\nSaaradhiGo", variables=['date', 'summary'],
        sample={'date': '24 Nov 2026', 'summary': 'Hyderabad: 120 trips completed, 9 cancelled, fares ₹21,400.00, '
                                                  'refunds ₹300.00, 0 SOS.'}),
})

_EXPIRING = dict(variables=['document', 'date', 'days'],
                 sample={'document': 'Vehicle insurance', 'date': '18 Dec 2026', 'days': '7'})
COPY.update({
    (DOCUMENT_EXPIRING, 'in_app'): dict(
        title='{document} expires on {date}',
        body='Your {document} expires in {days} days, on {date}. Upload the renewed one in Documents so '
             'you can keep driving after that day.', **_EXPIRING),
    (DOCUMENT_EXPIRING, 'push'): dict(
        title='{document} expires on {date}',
        body='{days} days left: upload the renewed {document} in Documents to keep driving.', **_EXPIRING),
})

#: Channels each key is seeded on. Anything not listed uses all of CHANNELS.
KEY_CHANNELS = {OPERATOR_CANCELLED: ('in_app', 'push'),
                OPERATOR_ENDED_RIDER: ('in_app', 'push'),
                OPERATOR_ENDED_DRIVER: ('in_app', 'push'),
                INCENTIVE_PROGRESS: ('in_app', 'push'),
                INCENTIVE_COMPLETED: ('in_app', 'push'),
                REFERRAL_REWARD: ('in_app', 'push'),
                PROMO_AVAILABLE: ('in_app', 'push'),
                PAYOUT_REVERSED: ('in_app', 'push'),
                PAYOUT_HELD: ('in_app', 'push'),
                REPORT_DAILY: ('email',),
                PICKUP_CODE_REMINDER: ('in_app', 'push'),
                PAYOUT_DETAILS_CHANGED: ('in_app', 'push', 'sms'),
                DOCUMENT_EXPIRING: ('in_app', 'push')}

#: Where a country reads differently from the shared copy (the US has no UPI).
COUNTRY_COPY = {
    (PAYOUT, 'email', 'US'): dict(
        body="Hi there,\n\nThis week's payout went out without you because we do not have payout "
             'details for you yet. Add a bank account in the app and your earnings will be '
             'included in the next run.\n\nYour earnings are safe and waiting for you.\n\nSaaradhiGo'),
}

COUNTRIES = ('IN', 'US')
CHANNELS = ('in_app', 'push', 'sms', 'email')


def dlt_text(body):
    """The body as DLT would be asked to approve it: placeholders become {#var#} slots."""
    return templating.PLACEHOLDER.sub(templating.DLT_SLOT, body)


def seed_rows():
    """`[(key, channel, country, fields, active)]` in a stable order."""
    rows = []
    for key in (COMMISSION, PAYOUT, OPERATOR_CANCELLED, OPERATOR_ENDED_RIDER,
                OPERATOR_ENDED_DRIVER, INCENTIVE_PROGRESS, INCENTIVE_COMPLETED, REFERRAL_REWARD,
                PROMO_AVAILABLE, PAYOUT_REVERSED, PICKUP_CODE_REMINDER, PAYOUT_DETAILS_CHANGED,
                DOCUMENT_EXPIRING, PAYOUT_HELD, REPORT_DAILY):
        for country in COUNTRIES:
            for channel in KEY_CHANNELS.get(key, CHANNELS):
                copy = {**COPY[(key, channel)], **COUNTRY_COPY.get((key, channel, country), {})}
                active = not (channel == 'sms' and country == 'IN')
                rows.append((key, channel, country, copy, active))
    return rows
