from django.db import models
from django.contrib.auth import get_user_model
from base.media import PrefixedUUIDPath, validate_document_file, validate_file_size, validate_image_file
from base.storage_backends import encrypted_private_storage, private_document_storage
from base.currency_stamp import CurrencyStampedModel
from base.money import MinorUnitsAmount
from base.db_indexes import PatternPrefixIndex
from base.encrypted import EncryptedCharField
from servers.driver.plates import normalised_plate_expression
from base.words import plural
# Create your models here.
User=get_user_model()
class Driver(models.Model):

    #: 24 Nov (owner): the reference people see (base.public_ref), never the database id.
    public_ref = models.CharField(max_length=24, unique=True, null=True, blank=True, editable=False)
    user_id=models.OneToOneField(User,on_delete=models.CASCADE,related_name='driver')
    license_doc=models.FileField(
        blank=True,
        max_length=512,
        null=True,
        storage=private_document_storage,
        upload_to=PrefixedUUIDPath('license_docs'),
        validators=[validate_document_file, validate_file_size],
    )
    license_doc_back=models.FileField(
        blank=True,
        max_length=512,
        null=True,
        storage=private_document_storage,
        upload_to=PrefixedUUIDPath('license_docs_back'),
        validators=[validate_document_file, validate_file_size],
    )
    license_expiry=models.DateField(blank=True,null=True)
    # MVAG 2025 driver records (2026-11-09): health and term insurance, induction training.
    # Expiry blocks the driver through the same sweeper as vehicle documents, but only where
    # the market's driver-records gate is on (`servers.driver.records`).
    health_insurance_policy_number=models.CharField(max_length=64,blank=True,default='')
    health_insurance_insurer=models.CharField(max_length=128,blank=True,default='')
    #: Sum insured in WHOLE units of the driver's country currency (5,00,000 INR is 500000).
    health_insurance_sum_insured=models.BigIntegerField(blank=True,null=True)
    health_insurance_expiry=models.DateField(blank=True,null=True)
    health_insurance_doc=models.FileField(
        blank=True,
        max_length=512,
        null=True,
        storage=private_document_storage,
        upload_to=PrefixedUUIDPath('health_insurance_docs'),
        validators=[validate_document_file, validate_file_size],
    )
    term_insurance_policy_number=models.CharField(max_length=64,blank=True,default='')
    term_insurance_insurer=models.CharField(max_length=128,blank=True,default='')
    #: Sum insured in WHOLE units of the driver's country currency (5,00,000 INR is 500000).
    term_insurance_sum_insured=models.BigIntegerField(blank=True,null=True)
    term_insurance_expiry=models.DateField(blank=True,null=True)
    term_insurance_doc=models.FileField(
        blank=True,
        max_length=512,
        null=True,
        storage=private_document_storage,
        upload_to=PrefixedUUIDPath('term_insurance_docs'),
        validators=[validate_document_file, validate_file_size],
    )
    induction_training_hours=models.DecimalField(max_digits=5,decimal_places=1,blank=True,null=True)
    induction_training_date=models.DateField(blank=True,null=True)
    induction_training_certificate=models.FileField(
        blank=True,
        max_length=512,
        null=True,
        storage=private_document_storage,
        upload_to=PrefixedUUIDPath('induction_certificates'),
        validators=[validate_document_file, validate_file_size],
    )
    status=models.CharField(max_length=20,choices=[
        ('online','Online'),('off','Off'),('active','Active'),
        ('on ride','On Ride'),('off ride','Off Ride'),('blocked','Blocked')
    ],default='off')
    total_trips=models.IntegerField(default=0)
    doc_status=models.CharField(max_length=20,choices=[
        ('pending','Pending'),('approved','Approved'),('rejected','Rejected')
    ],default='pending')
    ratings=models.DecimalField(max_digits=3,decimal_places=2,default=0.00)
    approved=models.BooleanField(default=False)
    #: QA test account (11 Nov): its sample files and details are seed data, never a real driver's.
    is_seed=models.BooleanField(default=False)
    active_vehicle=models.ForeignKey('Vehicle',on_delete=models.SET_NULL,null=True,blank=True)
    last_withdrawal_at=models.DateTimeField(null=True,blank=True)
    #: 25 Nov (owner): who reviews this driver's documents (KYC queue, bulk-assigned). Null: anyone.
    kyc_reviewer = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name='kyc_assigned_drivers')
    upi_id=models.CharField(max_length=256,blank=True,null=True,help_text='UPI ID for UPI payouts')
    uploaded_timestamp=models.DateTimeField(null=True,blank=True)
    doc_status_updated_at=models.DateTimeField(null=True,blank=True)
    doc_rejection_reason=models.TextField(blank=True,null=True)
    # If set in the future, the driver is locked out of going online
    # (and out of accepting new trips) until this timestamp. Used by:
    #   - MVA 2020 12h/24h fatigue cap (servers.driver.services)
    #   - Rolling cancellation cooldown (3 cancels in 24h -> 1h lockout)
    # Nullable so legacy drivers continue to work; default unlocked.
    fatigue_lockout_until=models.DateTimeField(null=True,blank=True,db_index=True)
    # SIMULATED dispatch eligibility for a QA test account. NOT an approval.
    #
    # `approved` is the output of a real MVA-2020 document review and stays
    # the only thing that means that. This flag says "this is a test account
    # and we are pretending, in QA". It is honoured only where
    # servers.driver.qa_eligibility.qa_simulation_allowed() is true -- an
    # explicit QA environment -- so the same row in production grants
    # nothing. A driver carrying this has doc_status 'pending' and shows as
    # KYC PENDING in the console, which is the truth.
    qa_simulated_eligibility=models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            'QA test account: simulated dispatch eligibility. Never a KYC '
            'approval, and ignored outside a QA environment.'
        ),
    )

    # ------------------------------------------------------------------
    # What a real driver provides (10 Nov), per the market's requirements
    # (servers.driver.requirements). Each item is reviewed in the console.
    # ------------------------------------------------------------------
    #: A new profile photo waits here until approved; riders keep seeing User.avatar meanwhile.
    photo_pending=models.FileField(blank=True, max_length=512, null=True, storage=private_document_storage,
        upload_to=PrefixedUUIDPath('driver_photos'), validators=[validate_image_file, validate_file_size])
    #: A changed legal name waits here until approved (it must match the licence).
    name_pending=models.CharField(max_length=256,blank=True,default='')
    license_number=models.CharField(max_length=32,blank=True,default='')
    #: US: the issuing state (two letters).
    license_state=models.CharField(max_length=8,blank=True,default='')
    #: India: ONLY the last four digits of Aadhaar are ever stored, with the document.
    aadhaar_last4=models.CharField(max_length=4,blank=True,default='')
    aadhaar_doc=models.FileField(blank=True, max_length=512, null=True, storage=private_document_storage,
        upload_to=PrefixedUUIDPath('aadhaar_docs'), validators=[validate_document_file, validate_file_size])
    #: India: PAN for TDS, encrypted at rest; shown masked.
    pan_number=EncryptedCharField(max_length=256,blank=True,default='')
    pan_doc=models.FileField(blank=True, max_length=512, null=True, storage=private_document_storage,
        upload_to=PrefixedUUIDPath('pan_docs'), validators=[validate_document_file, validate_file_size])
    police_verification_doc=models.FileField(blank=True, max_length=512, null=True, storage=private_document_storage,
        upload_to=PrefixedUUIDPath('police_verification_docs'), validators=[validate_document_file, validate_file_size])
    POLICE_CHOICES=[('not_submitted','Not submitted'),('pending','Pending'),('verified','Verified'),('failed','Failed')]
    police_verification_status=models.CharField(max_length=16,choices=POLICE_CHOICES,default='not_submitted')
    #: US: filled by the background-check provider later; nothing is collected here.
    BACKGROUND_CHOICES=[('not_started','Not started'),('pending','Pending'),('clear','Clear'),('consider','Consider'),('failed','Failed'),('suspended','Suspended')]
    background_check_status=models.CharField(max_length=16,choices=BACKGROUND_CHOICES,default='not_started')
    # 14 Nov (USA): the background check through a provider (servers.driver.background). The SSN is
    # never stored here: the driver enters it in the provider's own form.
    background_check_provider=models.CharField(max_length=32,blank=True,default='')
    background_check_ref=models.CharField(max_length=128,blank=True,default='')
    background_checked_at=models.DateTimeField(null=True,blank=True)
    #: FCRA: the disclosure was shown on its own page, then the driver authorised the check.
    background_disclosure_at=models.DateTimeField(null=True,blank=True)
    background_consent_at=models.DateTimeField(null=True,blank=True)
    #: Non-discrimination and accessibility (Idaho 49-3713): acknowledged at sign-up.
    accessibility_ack_at=models.DateTimeField(null=True,blank=True)
    address_proof_doc=models.FileField(blank=True, max_length=512, null=True, storage=private_document_storage,
        upload_to=PrefixedUUIDPath('address_proof_docs'), validators=[validate_document_file, validate_file_size])
    #: Bank or UPI changed: payouts wait 24 hours from here.
    payout_details_changed_at=models.DateTimeField(null=True,blank=True)
    #: US payouts: Stripe Connect Express. Bank details never touch SaaradhiGo.
    stripe_account_id=models.CharField(max_length=64,blank=True,default='')
    # 13 Nov: the driver asked to close the account and waits for the last payout (auth_user/closure.py).
    account_closing = models.BooleanField(default=False)
    STRIPE_CHOICES=[('not_started','Not started'),('in_progress','In progress'),('ready','Ready')]
    stripe_onboarding_status=models.CharField(max_length=16,choices=STRIPE_CHOICES,default='not_started')
    #: When each file column last changed, `{column: iso}` (10 Nov v2): "Uploaded 10 Nov" on its tile.
    file_times=models.JSONField(default=dict,blank=True)

    # ------------------------------------------------------------------
    # ADMIN SCOPE ANCHOR
    # ------------------------------------------------------------------
    # Which city's operations team owns this driver. It exists so a
    # Hyderabad City Ops Manager's driver list is Hyderabad's drivers, and
    # so a US-scoped admin cannot open an Indian driver's identity
    # documents. It is NOT dispatch, pricing or eligibility: nothing in the
    # rider or driver app reads it, and a driver is not restricted to
    # driving here.
    #
    # Nullable, and null means UNASSIGNED rather than "everywhere": an
    # unassigned driver is visible only at Global scope. That is the safe
    # direction, but it is also a hole -- a driver nobody can see is a
    # driver whose KYC nobody reviews -- so `check_geo_links` counts them
    # and the KYC queue reports the count rather than silently filtering
    # them away.
    home_city=models.ForeignKey(
        'admin_access.GeoNode',
        null=True, blank=True,
        on_delete=models.PROTECT,
        related_name='drivers',
        help_text=(
            'City whose operations team owns this driver, for admin scoping '
            'only. Does not limit where the driver may drive.'
        ),
    )

    def __str__(self) -> str:
        return self.user_id.full_name if self.user_id.full_name else self.user_id.phone_number

    @property
    def public_name(self) -> str:
        """The driver's name as a rider may see it: never a phone number.

        `str(driver)` falls back to the phone number when no name is on file,
        and the rider-facing payloads used it, so a rider's driver card read
        "+91..." (product phase 1 emulator run). Contacts stay masked.
        """
        return (self.user_id.full_name or '').strip() or 'Your driver'

    @property
    def console_name(self) -> str:
        """The driver's name as an operator sees it: the real name, else
        "Driver #18". Never a placeholder, never a phone number."""
        return (self.user_id.full_name or '').strip() or f'Driver #{self.pk}'


class VehicleType(models.Model):
    type=models.CharField(max_length=50,unique=True)
    description=models.TextField(blank=True,null=True)
    # Rider seats the class carries ("4 seats" on the choose-a-ride row).
    # Display only: pricing and dispatch never read it. Null = not set, and
    # the apps then say nothing about seats.
    seats = models.PositiveSmallIntegerField(null=True, blank=True)
    def __str__(self):
        return self.type
FUEL_TYPES = [('petrol', 'Petrol'), ('diesel', 'Diesel'), ('cng', 'CNG'), ('electric', 'Electric')]
VEHICLE_APPROVAL = [('pending', 'Pending'), ('approved', 'Approved'), ('rejected', 'Rejected'),
                    ('suspended', 'Suspended')]


class Vehicle(models.Model):

    # Fleet model (11 Dec): a car belongs to a driver or to a fleet owner, never both (check below).
    # PROTECT: a car with trips, fines or shifts never vanishes with an account.
    driver_id = models.ForeignKey(
        Driver,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
    )
    owner_kind = models.CharField(max_length=10, choices=[('driver', 'Driver'), ('fleet', 'Fleet')],
                                  default='driver')
    fleet_owner = models.ForeignKey('fleet.FleetOwner', null=True, blank=True, on_delete=models.PROTECT,
                                    related_name='vehicles')
    #: Null on cars added before 11 Dec; the driver app asks once. Fleet cars must have it.
    fuel_type = models.CharField(max_length=10, choices=FUEL_TYPES, null=True, blank=True)
    battery_kwh = models.DecimalField(max_digits=6, decimal_places=1, null=True, blank=True)
    rated_range_km = models.PositiveIntegerField(null=True, blank=True)
    #: Fleet cars are approved per vehicle. A driver-owned car's gate stays the driver's approval.
    approval_status = models.CharField(max_length=10, choices=VEHICLE_APPROVAL, default='pending')

    rc_doc = models.FileField(
        blank=True,
        max_length=512,
        null=True,
        storage=private_document_storage,
        upload_to=PrefixedUUIDPath('rc_docs'),
        validators=[validate_document_file, validate_file_size],
    )

    permit_doc = models.FileField(
        blank=True,
        max_length=512,
        null=True,
        storage=private_document_storage,
        upload_to=PrefixedUUIDPath('permit_docs'),
        validators=[validate_document_file, validate_file_size],
    )

    insurance_doc = models.FileField(
        blank=True,
        max_length=512,
        null=True,
        storage=private_document_storage,
        upload_to=PrefixedUUIDPath('insurance_docs'),
        validators=[validate_document_file, validate_file_size],
    )

    fitness_doc = models.FileField(
        blank=True,
        max_length=512,
        null=True,
        storage=private_document_storage,
        upload_to=PrefixedUUIDPath('fitness_docs'),
        validators=[validate_document_file, validate_file_size],
    )

    puc_doc = models.FileField(
        blank=True,
        max_length=512,
        null=True,
        storage=private_document_storage,
        upload_to=PrefixedUUIDPath('puc_docs'),
        validators=[validate_document_file, validate_file_size],
    )

    # The US safety inspection. The five columns above are India's statutory
    # set; the US requires vehicle registration (that is `rc_doc` -- the same
    # document under another name), proof of insurance, and in most states a
    # periodic safety inspection, which had nowhere to be stored.
    #
    # Without this column `servers/driver/compliance.py` reported the
    # inspection as required-but-unrecordable, which correctly counts as NOT
    # compliant -- so a US driver could be onboarded as far as a permanent
    # block and no further. Counting it as satisfied instead would have
    # approved a driver whose inspection nobody ever saw.
    #
    # Nullable and unused in India, so no Indian row changes.
    inspection_doc = models.FileField(
        blank=True,
        max_length=512,
        null=True,
        storage=private_document_storage,
        upload_to=PrefixedUUIDPath('inspection_docs'),
        validators=[validate_document_file, validate_file_size],
    )

    vehicle_type_id = models.ForeignKey(
        VehicleType,
        on_delete=models.CASCADE,
        related_name='vehicles'
    )

    brand = models.CharField(
        max_length=100,
        blank=True,
        null=True
    )

    model = models.CharField(
        max_length=100,
        blank=True,
        null=True
    )

    color = models.CharField(
        max_length=50,
        blank=True,
        null=True
    )

    year = models.IntegerField(
        blank=True,
        null=True
    )

    vehicle_number = models.CharField(
        max_length=20
    )

    capacity = models.IntegerField(
        default=1
    )
    #: QA test data (11 Nov), written by a seed; never a driver's own vehicle.
    is_seed = models.BooleanField(default=False)

    vehicle_pic = models.FileField(
        blank=True,
        max_length=512,
        null=True,
        storage=private_document_storage,
        upload_to=PrefixedUUIDPath('vehicle_pics'),
        validators=[validate_image_file, validate_file_size],
    )

    # Vehicle photos (10 Nov): `vehicle_pic` is the front; these are the other four views. Round 15: all
    # five live in the private bucket, served only by the signed-in API (servers/driver/vehicle_photos.py).
    photo_back = models.FileField(blank=True, max_length=512, null=True, storage=private_document_storage,
        upload_to=PrefixedUUIDPath('vehicle_pics'), validators=[validate_image_file, validate_file_size])
    photo_left = models.FileField(blank=True, max_length=512, null=True, storage=private_document_storage,
        upload_to=PrefixedUUIDPath('vehicle_pics'), validators=[validate_image_file, validate_file_size])
    photo_right = models.FileField(blank=True, max_length=512, null=True, storage=private_document_storage,
        upload_to=PrefixedUUIDPath('vehicle_pics'), validators=[validate_image_file, validate_file_size])
    photo_interior = models.FileField(blank=True, max_length=512, null=True, storage=private_document_storage,
        upload_to=PrefixedUUIDPath('vehicle_pics'), validators=[validate_image_file, validate_file_size])
    #: When each file column last changed, `{column: iso}` (see Driver.file_times).
    file_times = models.JSONField(default=dict, blank=True)
    #: The catalogue entry picked; NULL with `custom_make_model` when the driver chose "Other".
    catalogue_entry = models.ForeignKey('VehicleCatalogueEntry', null=True, blank=True,
                                        on_delete=models.SET_NULL, related_name='+')
    custom_make_model = models.BooleanField(default=False)

    status = models.CharField(
        max_length=20,
        choices=[
            ('active', 'Active'),
            ('inactive', 'Inactive'),
            ('under_maintenance', 'Under Maintenance'),
            # 12 Nov: replaced by a newer vehicle; kept for history, never on the road again.
            ('archived', 'Archived'),
        ],
        default='active'
    )

    insurance_expiry = models.DateField(
        blank=True,
        null=True
    )
    #: 14 Nov (USA): the state registration's expiry, and the number of doors (Idaho: 4 doors).
    registration_expiry = models.DateField(blank=True, null=True)
    doors = models.PositiveSmallIntegerField(blank=True, null=True)

    permit_expiry = models.DateField(
        blank=True,
        null=True
    )

    fitness_expiry = models.DateField(
        blank=True,
        null=True
    )

    puc_expiry = models.DateField(
        blank=True,
        null=True
    )

    # MVAG 2025 (2026-11-09): recorded by operations; nothing gates on them yet.
    ais140_device_id = models.CharField(max_length=64, blank=True, default='')
    ais140_fitted = models.BooleanField(null=True, blank=True)
    panic_button_device_id = models.CharField(max_length=64, blank=True, default='')
    panic_button_fitted = models.BooleanField(null=True, blank=True)

    class Meta:
        indexes = [
            # Console search finds a plate however it was typed
            # (`TS09AB1234`, `ts-09-ab-1234`): the stored value is left as
            # the driver entered it and this indexes its normalised form,
            # the same expression `servers.search` filters on. On
            # PostgreSQL it carries `text_pattern_ops` so the prefix match
            # uses it too; see `base.db_indexes`.
            PatternPrefixIndex(normalised_plate_expression(), name='vehicle_plate_norm_idx'),
        ]
        constraints = [
            # 12 Nov (console QA, D-18 had two active TS09QT0059): one active vehicle per driver,
            # and a plate belongs to one active vehicle anywhere, however it was typed.
            models.UniqueConstraint(fields=['driver_id'], condition=models.Q(status='active'),
                                    name='vehicle_one_active_per_driver'),
            models.UniqueConstraint(normalised_plate_expression(), condition=models.Q(status='active'),
                                    name='vehicle_active_plate_unique'),
            models.CheckConstraint(
                condition=(models.Q(owner_kind='driver', driver_id__isnull=False, fleet_owner__isnull=True)
                           | models.Q(owner_kind='fleet', driver_id__isnull=True, fleet_owner__isnull=False)),
                name='vehicle_one_owner'),
        ]

    def __str__(self) -> str:
        return f'{self.vehicle_number} - {self.driver_id or self.fleet_owner}'
class DriverSession(models.Model):
    """One row per online -> offline interval for fatigue tracking.

    Motor Vehicles Aggregator Guidelines 2020 cap a driver's active
    duration at 12 hours in any rolling 24-hour window. We use this
    table to compute the rolling total at trip-accept time; the gate
    lives in `servers.driver.services.fatigue_check`. A session is
    created on driver_online (channels consumer) and closed on
    driver_offline; reconnects within a short grace period extend the
    same session rather than creating a new one.

    `duration_seconds` is the sum of completed wall-clock seconds; for
    a still-open session callers should add `now() - started_at` on top.
    """
    driver = models.ForeignKey(
        Driver,
        on_delete=models.CASCADE,
        related_name='sessions',
    )
    started_at = models.DateTimeField(db_index=True)
    ended_at = models.DateTimeField(null=True, blank=True, db_index=True)
    duration_seconds = models.PositiveIntegerField(default=0)
    # Why the session ended: 'offline', 'disconnect_timeout',
    # 'forced_logout_fatigue', 'shift_change', 'admin_close'.
    end_reason = models.CharField(max_length=32, blank=True, default='')

    class Meta:
        indexes = [
            models.Index(fields=['driver', '-started_at'], name='session_driver_recent_idx'),
        ]
        ordering = ['-started_at']

    def __str__(self):
        return f'Session {self.id} driver={self.driver_id} {self.started_at}'


class DriverCancellation(models.Model):
    """Tracks driver-initiated cancellations after accepting a trip.

    Used by the rolling-cancellation cooldown rule: N cancellations
    in 24 hours triggers a temporary online lockout
    (`Driver.fatigue_lockout_until`). Also fed into the driver rating
    decay so a chronic canceller's rating drifts down.
    """
    REASON_CHOICES = [
        ('no_show', 'Rider no-show'),
        ('vehicle_issue', 'Vehicle issue'),
        ('safety', 'Safety concern'),
        ('personal', 'Personal'),
        ('other', 'Other'),
    ]
    driver = models.ForeignKey(
        Driver,
        on_delete=models.CASCADE,
        related_name='cancellations',
    )
    trip = models.ForeignKey(
        'ride.Trip',
        on_delete=models.CASCADE,
        related_name='driver_cancellations',
    )
    reason = models.CharField(max_length=32, choices=REASON_CHOICES)
    note = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=['driver', '-created_at'], name='cancel_driver_recent_idx'),
        ]
        ordering = ['-created_at']

    def __str__(self):
        return f'Cancel driver={self.driver_id} trip={self.trip_id} reason={self.reason}'


class WithdrawalRequest(CurrencyStampedModel, models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('processed', 'Processed'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
        # The provider request was issued and we never learned the outcome -- a
        # timeout or a 5xx. Distinct from 'failed', which asserts no money moved.
        #
        # Money stays held: the wallet is NOT refunded, because Cashfree may have
        # paid the driver and a refund on top of that is a double credit. The row
        # waits for a human to check the provider and move it to 'processed' or
        # 'failed'. There is no automated resolution because no provider status
        # call has been verified against the sandbox.
        ('unresolved', 'Unresolved - provider outcome unknown'),
        # Paid, then reversed by the bank (AUDIT 27.71): the amount is back in the wallet
        # as a `refund_reversed_withdrawal` line.
        ('reversed', 'Reversed after payment'),
        # Reported paid by the provider after it had failed and been refunded (AUDIT 27.72):
        # frozen, no money moves, until Finance decides (servers/payments/payout_conflict.py).
        ('conflict', 'Paid after refund - Finance to decide'),
    ]
    PAYOUT_METHOD_CHOICES = [
        ('bank', 'Bank Transfer'),
        ('upi', 'UPI Payout'),
    ]
    # Where a payout's currency comes from: the driver's wallet, which is their
    # home market. A payout has no trip, so there is nothing more specific to
    # ask -- and paying a driver in the currency of whichever zone their last
    # ride happened to be in would be wrong, not merely imprecise.
    currency_source_fields = ()

    def _derive_currency(self):
        from base.money import normalize_currency
        from servers.rider.models import Wallet

        try:
            wallet = Wallet.objects.filter(
                user_id=self.driver.user_id_id).first()
        except Exception:
            wallet = None
        if wallet and wallet.currency:
            return normalize_currency(wallet.currency)
        return None

    #: 24 Nov (owner): the reference people see (base.public_ref), never the database id.
    public_ref = models.CharField(max_length=24, unique=True, null=True, blank=True, editable=False)
    driver = models.ForeignKey(Driver, on_delete=models.CASCADE, related_name='withdrawal_requests')
    # Minor units of `currency` (base/money.py); `amount` is the Decimal view.
    amount_minor = models.BigIntegerField()
    amount = MinorUnitsAmount('amount_minor')
    # The currency this amount is in, stamped at write time from the trip's
    # zone. Denormalised on purpose: the currency a row was written in is a
    # FACT about that row, not a lookup against today's zone configuration --
    # same reasoning as the already-stored `zone_code` and `rate_card_version`.
    # Without it, every cross-market Sum() in this codebase is a meaningless
    # number and nothing says so.
    currency = models.CharField(max_length=3, db_index=True)
    payout_method = models.CharField(max_length=20, choices=PAYOUT_METHOD_CHOICES, default='upi')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    requested_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    admin_notes = models.TextField(blank=True, null=True)
    payout_reference_id = models.CharField(max_length=256, blank=True, null=True, help_text='Reference ID for tracking the payout')
    payout_status = models.CharField(max_length=50, blank=True, null=True, help_text='Current status from payment gateway (created, processing, processed, failed)')
    payout_mode = models.CharField(max_length=20, blank=True, null=True, help_text='Payout mode (UPI, bank_transfer, etc.)')
    failure_count = models.IntegerField(default=0, help_text='Number of times payout attempt failed')
    last_failure_at = models.DateTimeField(null=True, blank=True, help_text='Timestamp of last failure')
    failure_reason = models.CharField(max_length=255, blank=True, null=True, help_text='Reason for last failure')
    # The transfer fee actually charged on this request, in minor units, stamped
    # at creation from `payout_config.withdrawal_fee` (the one source of the fee
    # a driver is shown). The gateway is sent `amount_minor - fee_minor`.
    fee_minor = models.BigIntegerField(default=0)
    # `driver` (the driver asked) or `scheduled` (the weekly run created it).
    origin = models.CharField(max_length=12, default='driver')
    # Finance has flagged this payout for a closer look. Moves no money.
    investigation_note = models.TextField(blank=True, default='')
    investigation_since = models.DateTimeField(null=True, blank=True)
    investigation_by_label = models.CharField(max_length=255, blank=True, default='')
    #: QA test data (11 Nov), written by a seed or a gate run.
    is_seed = models.BooleanField(default=False)

    def __str__(self):
        return f'Withdrawal {self.id} - Driver {self.driver} - {self.amount}'

    class Meta:
        ordering = ['-requested_at']
        indexes = [
            # The payout queue's date filter and the stuck-payout check
            # (status = processed, processed_at older than N hours).
            models.Index(fields=['-requested_at'], name='withdrawal_requested_idx'),
            models.Index(fields=['status', 'processed_at'], name='withdrawal_status_proc_idx'),
        ]


class DriverUPIContact(models.Model):
    """
    Stores payment gateway contact and fund account information for drivers
    to enable UPI payouts without recreating contacts each time.
    """
    driver = models.OneToOneField(Driver, on_delete=models.CASCADE, related_name='upi_contact')
    gateway_contact_id = models.CharField(max_length=256, blank=True, null=True)
    gateway_fund_account_id = models.CharField(max_length=256, blank=True, null=True)
    # Which provider issued the two ids above. A contact / fund account id belongs to ONE
    # provider: it is reused only when this equals the provider paying now, so a Cashfree id is
    # never sent to Razorpay (or the reverse). NULL = recorded before this field existed.
    gateway_provider = models.CharField(max_length=32, blank=True, null=True)
    upi_id = models.CharField(max_length=256, blank=True, null=True, help_text='UPI ID stored at time of contact creation')
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(auto_now=True)
    is_active = models.BooleanField(default=True)
    
    def __str__(self):
        return f'UPI Contact for {self.driver}'
    
    class Meta:
        verbose_name = 'Driver UPI Contact'
        verbose_name_plural = 'Driver UPI Contacts'


class DriverBankAccount(models.Model):
    """
    Stores bank account details for a driver for payouts.
    """
    driver = models.OneToOneField(Driver, on_delete=models.CASCADE, related_name='bank_account')
    bank_name = models.CharField(max_length=256)
    #: Encrypted at rest (10 Nov); compare accounts with `account_fingerprint`.
    account_number = EncryptedCharField(max_length=256)
    ifsc_code = models.CharField(max_length=20)
    account_fingerprint = models.CharField(max_length=64, blank=True, default='', db_index=True)
    holder_name = models.CharField(max_length=256, blank=True, default='')
    branch = models.CharField(max_length=256, blank=True, default='')
    VERIFY_CHOICES = [('pending', 'Pending'), ('pending_config', 'Verification pending (config)'),
                      ('verified', 'Verified'), ('failed', 'Failed')]
    verification_status = models.CharField(max_length=16, choices=VERIFY_CHOICES, default='pending')
    verified_name = models.CharField(max_length=256, blank=True, default='')

    def save(self, *args, **kwargs):
        from base.encrypted import fingerprint
        self.account_fingerprint = fingerprint(self.account_number)
        super().save(*args, **kwargs)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Bank Account for {self.driver}"


class IncentiveQuest(models.Model):
    """
    Defines a quest/incentive for drivers to complete.
    e.g. Complete 10 trips this week to get ₹500.
    """
    title = models.CharField(max_length=256)
    description = models.TextField(blank=True, default='')
    target_trips = models.PositiveIntegerField(help_text='Number of trips required to complete the quest')
    # Minor units of `currency`. Quests are not zone-scoped yet, so the
    # currency is set explicitly rather than stamped.
    reward_amount_minor = models.BigIntegerField()
    reward_amount = MinorUnitsAmount('reward_amount_minor')
    currency = models.CharField(max_length=3, default='INR', db_index=True)
    start_date = models.DateTimeField()
    end_date = models.DateTimeField()
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.title} ({plural(self.target_trips, 'trip')} for {self.reward_amount})"


# ---------------------------------------------------------------------------
# Drivers & KYC module (operator console, module 3)
# ---------------------------------------------------------------------------

class DriverDocumentReview(models.Model):
    """One operator decision on one document. The latest row per document is
    its review state; older rows are its history.

    Needed because `Driver.doc_status` / `doc_rejection_reason` hold ONE
    state for the whole driver, and the console reviews each document on its
    own. Those two columns stay what the driver app reads: a rejection here
    also writes them, so the driver sees the reason in the app they have.

    `file_name` is the stored file the decision was about. A re-upload has a
    different name, so the document is back to "not reviewed" without anyone
    having to reset it.
    """

    APPROVED = 'approved'
    REJECTED = 'rejected'
    STATE_CHOICES = [(APPROVED, 'Approved'), (REJECTED, 'Rejected')]

    driver = models.ForeignKey(Driver, on_delete=models.CASCADE,
                               related_name='document_reviews')
    vehicle = models.ForeignKey('Vehicle', on_delete=models.CASCADE, null=True, blank=True,
                                related_name='document_reviews')
    document_key = models.CharField(max_length=32)
    file_name = models.CharField(max_length=512, blank=True, default='')
    state = models.CharField(max_length=10, choices=STATE_CHOICES)
    #: Shown to the driver on a rejection.
    reason = models.TextField(blank=True, default='')
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='+')
    reviewed_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [models.Index(fields=['driver', 'document_key', '-reviewed_at'],
                                name='doc_review_driver_key_idx')]

    def __str__(self):
        return f'DriverDocumentReview driver={self.driver_id} {self.document_key} {self.state}'


class DriverSuspension(models.Model):
    """An operator suspension. Active while `lifted_at` is NULL.

    Suspending writes the same two columns the licence-expiry sweeper writes
    (`status='blocked'`, `approved=False`), which is what the dispatch gates
    already check (`qa_eligibility.may_operate` at socket connect and on
    accept, `status == 'blocked'` on offers): no new dispatch rule.
    `previous_approved` is what reinstating restores.
    """

    REASON_CHOICES = [
        ('documents', 'Document problem'),
        ('safety', 'Safety concern'),
        ('fraud', 'Suspected fraud'),
        ('conduct', 'Conduct / complaints'),
        ('rider_complaints', 'Repeated rider complaints'),
        ('other', 'Other (note required)'),
        ('deactivated', 'Permanently deactivated'),
        # 14 Nov (USA): a rider's impairment report (Idaho 49-3709) and a background check result.
        ('zero_tolerance', 'Zero tolerance report (drugs or alcohol)'),
        ('background_check', 'Background check'),
    ]

    driver = models.ForeignKey(Driver, on_delete=models.CASCADE, related_name='suspensions')
    reason_code = models.CharField(max_length=32, choices=REASON_CHOICES)
    note = models.TextField(blank=True, default='')
    previous_approved = models.BooleanField(default=False)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='+')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    lifted_at = models.DateTimeField(null=True, blank=True)
    lifted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='+')
    lift_note = models.TextField(blank=True, default='')

    class Meta:
        constraints = [
            # Suspending twice is the same suspension.
            models.UniqueConstraint(fields=['driver'], condition=models.Q(lifted_at__isnull=True),
                                    name='driver_one_active_suspension'),
        ]

    def __str__(self):
        return f'DriverSuspension driver={self.driver_id} {self.reason_code}'


class DriverNote(models.Model):
    """An internal operator note. Never shown to the driver."""

    driver = models.ForeignKey(Driver, on_delete=models.CASCADE, related_name='operator_notes')
    body = models.TextField()
    author = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                               related_name='+')
    idempotency_key = models.CharField(max_length=200, unique=True, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    def __str__(self):
        return f'DriverNote driver={self.driver_id}'


class DriverAddress(models.Model):
    """A driver's current or permanent address (10 Nov). State is a code from the market's list."""

    CURRENT, PERMANENT = 'current', 'permanent'
    driver = models.ForeignKey(Driver, on_delete=models.CASCADE, related_name='addresses')
    kind = models.CharField(max_length=10, choices=[(CURRENT, 'Current'), (PERMANENT, 'Permanent')])
    line1 = models.CharField(max_length=256)
    line2 = models.CharField(max_length=256, blank=True, default='')
    city = models.CharField(max_length=128)
    state_code = models.CharField(max_length=8)
    postal_code = models.CharField(max_length=10)
    country = models.CharField(max_length=2)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['driver', 'kind'], name='driver_address_one_per_kind')]


class DriverEmergencyContact(models.Model):
    """One of a driver's two emergency contacts (10 Nov). Shown to support and ops during an SOS,
    never to riders. `User.emergency_contact` stays as the legacy single number."""

    RELATIONSHIPS = [('spouse', 'Spouse or partner'), ('parent', 'Parent'), ('sibling', 'Brother or sister'),
                     ('child', 'Son or daughter'), ('relative', 'Other relative'), ('friend', 'Friend'),
                     ('other', 'Other')]
    driver = models.ForeignKey(Driver, on_delete=models.CASCADE, related_name='emergency_contacts')
    position = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=128)
    relationship = models.CharField(max_length=16, choices=RELATIONSHIPS)
    phone_number = models.CharField(max_length=20)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['position']
        constraints = [
            models.UniqueConstraint(fields=['driver', 'position'], name='driver_emergency_one_per_position'),
            models.CheckConstraint(condition=models.Q(position__in=[1, 2]), name='driver_emergency_position_1_2'),
        ]


class VehicleCatalogueEntry(models.Model):
    """Makes and models a driver picks from, per country and vehicle type (10 Nov).

    US: NHTSA vPIC (passenger cars and SUVs). India: a curated list of common models, for admins
    to extend. "Other" is not a row: the vehicle is saved with `custom_make_model` and reviewed.
    """

    country = models.CharField(max_length=2)
    vehicle_type = models.CharField(max_length=32)
    make = models.CharField(max_length=64)
    model = models.CharField(max_length=128)
    source = models.CharField(max_length=128, blank=True, default='')
    curated = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['make', 'model']
        constraints = [models.UniqueConstraint(fields=['country', 'vehicle_type', 'make', 'model'],
                                               name='vehicle_catalogue_unique')]
        indexes = [models.Index(fields=['country', 'vehicle_type', 'is_active'], name='vehicle_cat_lookup_idx')]

    def __str__(self):
        return f'{self.country} {self.vehicle_type} {self.make} {self.model}'



class DocumentVerification(models.Model):
    """One automated check of a driver's papers (12 Nov): licence (Sarathi/Parivahan), RC (VAHAN),
    Aadhaar (DigiLocker), name on document, face match, police verification. Insert-only; the
    console shows the latest per check. detail holds outcomes, never the document or personal data."""
    CHECKS = ('name_match', 'licence', 'rc', 'aadhaar', 'face_match', 'police')

    driver = models.ForeignKey(Driver, on_delete=models.CASCADE, related_name='verifications')
    vehicle = models.ForeignKey(Vehicle, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    kind = models.CharField(max_length=16)
    status = models.CharField(max_length=16)
    provider = models.CharField(max_length=32)
    detail = models.JSONField(default=dict, blank=True)
    checked_by = models.ForeignKey(User, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name='+')
    checked_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [models.Index(fields=['driver', 'kind', '-checked_at'], name='docverif_latest_idx')]


class TollClaim(CurrencyStampedModel, models.Model):
    """A toll the driver paid that was not in the trip's locked fare (step 3, 29 Nov).

    Filed by the driver within 48 hours of the trip ending, with the receipt. An operator with
    `finance.adjust` sends it for approval and a second person approves it (`finance.toll_claim`,
    always a checker); the executor pays it back into the driver's balance. Tolls that were in the
    fare are already paid back at settlement and are never claimed.
    """
    SUBMITTED, SENT, PAID, REJECTED = 'submitted', 'sent_for_approval', 'paid', 'rejected'
    STATUSES = [(SUBMITTED, 'Submitted'), (SENT, 'Sent for approval'), (PAID, 'Paid back'),
                (REJECTED, 'Not paid')]

    driver = models.ForeignKey(Driver, on_delete=models.PROTECT, related_name='toll_claims')
    trip = models.ForeignKey('ride.Trip', on_delete=models.PROTECT, related_name='toll_claims')
    amount_minor = models.BigIntegerField()
    amount = MinorUnitsAmount('amount_minor')
    currency = models.CharField(max_length=3)
    plaza = models.CharField(max_length=120)
    note = models.CharField(max_length=500, blank=True, default='')
    receipt = models.FileField(
        max_length=512, storage=private_document_storage, upload_to=PrefixedUUIDPath('toll_receipts'),
        validators=[validate_document_file, validate_file_size])
    status = models.CharField(max_length=20, choices=STATUSES, default=SUBMITTED, db_index=True)
    approval_request = models.ForeignKey('approvals.ApprovalRequest', null=True, blank=True,
                                         on_delete=models.SET_NULL, related_name='+')
    wallet_transaction = models.ForeignKey('rider.WalletTransaction', null=True, blank=True,
                                           on_delete=models.SET_NULL, related_name='+')
    decision_reason = models.CharField(max_length=500, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    currency_source_fields = ('trip',)

    class Meta:
        indexes = [models.Index(fields=['status', '-created_at'], name='tollclaim_queue_idx')]


class GigWorkerExport(models.Model):
    """One run of the Telangana gig-worker database export (Act 21 of 2026 s. 10; servers/driver/gig_export.py).
    One row per period, so a repeated run never makes a second file; the CSV lives in the private bucket."""

    period = models.CharField(max_length=10, unique=True)
    period_start = models.DateField()
    period_end = models.DateField()
    file = models.FileField(max_length=512, storage=encrypted_private_storage, blank=True,
                            upload_to=PrefixedUUIDPath('gig_worker_exports'))
    sha256 = models.CharField(max_length=64)
    row_count = models.PositiveIntegerField(default=0)
    #: Counts only (rows, exclusions by reason); never a name, number or id.
    counts = models.JSONField(default=dict)
    columns = models.JSONField(default=list)
    created_by_label = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    rebuilt_at = models.DateTimeField(null=True, blank=True)
    #: Set when retention removed the file (TELANGANA_EXPORT_RETENTION_MONTHS); the row and counts stay.
    file_deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-period_start']

    def __str__(self):
        return f'GigWorkerExport {self.period} rows={self.row_count}'


class GigWorkerExportUpload(models.Model):
    """Ops uploaded an export to the Welfare Board's portal: who, when, the Board's reference.
    Holds no personal data, so it outlives the file (docs/telangana-gig-worker-export.md)."""

    export = models.ForeignKey(GigWorkerExport, on_delete=models.PROTECT, related_name='uploads')
    uploaded_at = models.DateTimeField()
    board_reference = models.CharField(max_length=100)
    note = models.CharField(max_length=500, blank=True, default='')
    recorded_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')
    recorded_by_label = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-uploaded_at', '-id']


class GigBoardNoticeAcceptance(models.Model):
    """A driver accepted one version of the Welfare Board data-sharing notice (servers/driver/gig_board_notice.py).
    Append-only log; the IP is cleared when the account is anonymised."""

    driver = models.ForeignKey(Driver, on_delete=models.CASCADE, related_name='gig_board_notice_acceptances')
    version = models.CharField(max_length=40)
    language = models.CharField(max_length=5)
    accepted_at = models.DateTimeField(auto_now_add=True)
    app_version = models.CharField(max_length=40, blank=True, default='')
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ['-accepted_at', '-id']
        constraints = [models.UniqueConstraint(fields=['driver', 'version'], name='gig_notice_once_per_version')]
