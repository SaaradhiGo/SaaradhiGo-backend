"""Fleet model, L1 (design: internal-docs reports/design/FLEET-MODEL.md §1).

A fleet driver on shift looks to the rest of the system like a driver with an active vehicle:
check-out sets `Driver.active_vehicle`, check-in clears it. Everything here sits around the shift.
"""
from django.conf import settings
from django.db import models

from base.media import PrefixedUUIDPath, validate_file_size, validate_image_file
from base.storage_backends import private_document_storage

OWNER_KINDS = [('saaradhigo', 'SaaradhiGo'), ('partner', 'Partner')]
OWNER_STATUS = [('onboarding', 'Onboarding'), ('active', 'Active'), ('suspended', 'Suspended'),
                ('closed', 'Closed')]
ENGAGEMENT_TYPES = [('employee', 'Employee'), ('contractor', 'Contractor'), ('renter', 'Renter')]
ENGAGEMENT_STATUS = [('active', 'Active'), ('superseded', 'Superseded'), ('ended', 'Ended')]
PLANNED, ACTIVE, CLOSED, CLOSED_BY_OPS, CANCELLED = 'planned', 'active', 'closed', 'closed_by_ops', 'cancelled'
SHIFT_STATUS = [(PLANNED, 'Planned'), (ACTIVE, 'Active'), (CLOSED, 'Closed'),
                (CLOSED_BY_OPS, 'Closed by ops'), (CANCELLED, 'Cancelled')]
CHECK_OUT, CHECK_IN, OPS_CLOSE = 'check_out', 'check_in', 'ops_close'
PHOTO_KINDS = [('front', 'Front'), ('back', 'Back'), ('left', 'Left side'), ('right', 'Right side'),
               ('interior', 'Interior'), ('dashboard', 'Dashboard'), ('damage', 'Damage')]


class FleetOwner(models.Model):
    kind = models.CharField(max_length=12, choices=OWNER_KINDS)
    legal_name = models.CharField(max_length=200)
    trading_name = models.CharField(max_length=200, blank=True, default='')
    country = models.CharField(max_length=2)
    home_node = models.ForeignKey('admin_access.GeoNode', null=True, blank=True, on_delete=models.PROTECT,
                                  related_name='fleet_owners')
    #: References only (GSTIN, PAN, EIN), never documents.
    tax_ids = models.JSONField(default=dict, blank=True)
    #: Tokenised like a driver's payout details; the fleet payout is L4.
    payout_method = models.JSONField(default=dict, blank=True)
    contact_email = models.EmailField(blank=True, default='')
    status = models.CharField(max_length=12, choices=OWNER_STATUS, default='onboarding')
    agreement_file = models.FileField(blank=True, null=True, max_length=512, storage=private_document_storage,
                                      upload_to=PrefixedUUIDPath('fleet_agreements'))
    agreement_version = models.CharField(max_length=32, blank=True, default='')
    agreement_signed_on = models.DateField(null=True, blank=True)
    #: §2.1: an active shift this long past its planned end raises an alert.
    overdue_alert_minutes = models.PositiveIntegerField(default=30)
    #: §2.1: cash not handed over this long after check-in becomes a pending shortfall.
    cash_window_hours = models.PositiveIntegerField(default=24)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # One SaaradhiGo row per country.
            models.UniqueConstraint(fields=['country'], condition=models.Q(kind='saaradhigo'),
                                    name='fleet_owner_one_saaradhigo_per_country'),
        ]

    def __str__(self):
        return self.trading_name or self.legal_name


class FleetOwnerMember(models.Model):
    """A fleet owner's own user (partner staff). Their console login is L6; L2 uses it for photos."""
    fleet_owner = models.ForeignKey(FleetOwner, on_delete=models.PROTECT, related_name='members')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='fleet_memberships')
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['fleet_owner', 'user'], name='fleet_member_unique')]


class DriverEngagement(models.Model):
    """How a driver works for a fleet. Terms change by a new version, never an edit: statements cite it."""
    driver = models.ForeignKey('driver.Driver', on_delete=models.PROTECT, related_name='engagements')
    fleet_owner = models.ForeignKey(FleetOwner, on_delete=models.PROTECT, related_name='engagements')
    type = models.CharField(max_length=12, choices=ENGAGEMENT_TYPES)
    version = models.PositiveIntegerField(default=1)
    previous = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    #: In the fleet owner's currency: pay, share %, or rent/deposit/km allowance/fuel rule.
    terms = models.JSONField(default=dict)
    currency = models.CharField(max_length=3, blank=True, default='')
    starts_on = models.DateField()
    ends_on = models.DateField(null=True, blank=True)
    agreement_file = models.FileField(blank=True, null=True, max_length=512, storage=private_document_storage,
                                      upload_to=PrefixedUUIDPath('fleet_agreements'))
    agreement_version = models.CharField(max_length=32, blank=True, default='')
    status = models.CharField(max_length=12, choices=ENGAGEMENT_STATUS, default='active')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['driver'], condition=models.Q(status='active'),
                                    name='engagement_one_active_per_driver'),
        ]


class Shift(models.Model):
    driver = models.ForeignKey('driver.Driver', on_delete=models.PROTECT, related_name='shifts')
    vehicle = models.ForeignKey('driver.Vehicle', on_delete=models.PROTECT, related_name='shifts')
    engagement = models.ForeignKey(DriverEngagement, on_delete=models.PROTECT, related_name='shifts')
    planned_start = models.DateTimeField()
    planned_end = models.DateTimeField()
    status = models.CharField(max_length=14, choices=SHIFT_STATUS, default=PLANNED)
    checked_out_at = models.DateTimeField(null=True, blank=True)
    checked_in_at = models.DateTimeField(null=True, blank=True)
    handed_over_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                       on_delete=models.SET_NULL, related_name='+')
    closed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                  on_delete=models.SET_NULL, related_name='+')
    close_reason = models.TextField(blank=True, default='')
    #: Set when the car is suspended mid-trip: the sweep ends the shift once the trip is over.
    end_requested_reason = models.CharField(max_length=40, blank=True, default='')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['vehicle'], condition=models.Q(status=ACTIVE),
                                    name='shift_one_active_per_vehicle'),
            models.UniqueConstraint(fields=['driver'], condition=models.Q(status=ACTIVE),
                                    name='shift_one_active_per_driver'),
            models.CheckConstraint(condition=models.Q(planned_end__gt=models.F('planned_start')),
                                   name='shift_end_after_start'),
        ]
        indexes = [models.Index(fields=['status', 'planned_end'], name='shift_status_end_idx')]


class HandoverRecord(models.Model):
    """One at check-out, one at check-in (or an ops close). The numbers outlive the photos."""
    shift = models.ForeignKey(Shift, on_delete=models.PROTECT, related_name='handovers')
    kind = models.CharField(max_length=10, choices=[(CHECK_OUT, 'Check-out'), (CHECK_IN, 'Check-in'),
                                                    (OPS_CLOSE, 'Closed by ops')])
    odometer_km = models.PositiveIntegerField()
    fuel_percent = models.PositiveSmallIntegerField(null=True, blank=True)
    battery_percent = models.PositiveSmallIntegerField(null=True, blank=True)
    range_km = models.PositiveIntegerField(null=True, blank=True)
    #: Answers to the fleet owner's checklist template, `{question: answer}`.
    checklist = models.JSONField(default=dict, blank=True)
    #: `[{"ref": "d1", "notes": "..."}]`; empty means no damage. Kept so check-in compares with check-out.
    damage = models.JSONField(default=list, blank=True)
    currency = models.CharField(max_length=3, blank=True, default='')
    cash_expected_minor = models.BigIntegerField(null=True, blank=True)
    #: What the driver says they handed over; only `cash_confirmed_minor` (the receiver's) counts.
    cash_handed_minor = models.BigIntegerField(null=True, blank=True)
    cash_confirmed_minor = models.BigIntegerField(null=True, blank=True)
    cash_received_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                         on_delete=models.SET_NULL, related_name='+')
    cash_received_at = models.DateTimeField(null=True, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['shift', 'kind'], name='handover_one_per_kind'),
        ]


class HandoverPhoto(models.Model):
    """A handover or damage photo in the deployment's private bucket. Opened only through the API (`photo_file`)."""
    handover = models.ForeignKey(HandoverRecord, on_delete=models.CASCADE, related_name='photos')
    kind = models.CharField(max_length=10, choices=PHOTO_KINDS)
    damage_ref = models.CharField(max_length=16, blank=True, default='')
    file = models.FileField(max_length=512, storage=private_document_storage,
                            upload_to=PrefixedUUIDPath('fleet_photos'),
                            validators=[validate_image_file, validate_file_size])
    #: Linked to an open accident, fine or dispute: retention keeps it until the case closes.
    hold = models.BooleanField(default=False)
    hold_reason = models.CharField(max_length=200, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)


class ChargeStop(models.Model):
    shift = models.ForeignKey(Shift, on_delete=models.PROTECT, related_name='charge_stops')
    at = models.DateTimeField()
    place = models.CharField(max_length=200, blank=True, default='')
    lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    battery_before = models.PositiveSmallIntegerField()
    battery_after = models.PositiveSmallIntegerField()
    kwh = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, blank=True, default='')
    cost_minor = models.BigIntegerField(null=True, blank=True)
    paid_by = models.CharField(max_length=10, choices=[('fleet_card', 'Fleet card'), ('driver', 'Driver')],
                               default='fleet_card')
    created_at = models.DateTimeField(auto_now_add=True)


class FleetPhotoRetention(models.Model):
    """How long handover photos are kept, per country (default 24 months; lawyer to confirm, §7)."""
    country = models.CharField(max_length=2, unique=True)
    months = models.PositiveSmallIntegerField(default=24)
    updated_at = models.DateTimeField(auto_now=True)


SHORTFALL_STATUS = [('pending', 'Pending'), ('confirmed', 'Confirmed'), ('waived', 'Waived'),
                    ('cleared', 'Cleared: received in full')]


class CashShortfall(models.Model):
    """Cash expected at check-in and not handed over in the window (§2.1). No ledger posting: that is L4."""
    shift = models.OneToOneField(Shift, on_delete=models.PROTECT, related_name='cash_shortfall')
    driver = models.ForeignKey('driver.Driver', on_delete=models.PROTECT, related_name='fleet_cash_shortfalls')
    fleet_owner = models.ForeignKey(FleetOwner, on_delete=models.PROTECT, related_name='cash_shortfalls')
    currency = models.CharField(max_length=3, blank=True, default='')
    amount_minor = models.BigIntegerField()
    status = models.CharField(max_length=10, choices=SHORTFALL_STATUS, default='pending')
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_reason = models.TextField(blank=True, default='')
    approval_request_id = models.BigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
