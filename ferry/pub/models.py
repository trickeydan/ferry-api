from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone

from ferry.accounts.models import User


class PubQuerySet(models.QuerySet):
    def for_user(self, user: User) -> PubQuerySet:
        return self.all()

    def active(self) -> PubQuerySet:
        return self.filter(is_active=True)


PubManager = models.Manager.from_queryset(PubQuerySet)


class Pub(models.Model):
    id = models.UUIDField(verbose_name="ID", primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(unique=True, max_length=50)
    emoji = models.CharField(max_length=1)
    map_url = models.URLField()
    menu_url = models.URLField(blank=True)
    booking_url = models.URLField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)

    objects = PubManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                "is_default",
                condition=models.Q(is_default=True),
                name="unique_default_pub",
                violation_error_message="Another pub is already the default",
            )
        ]

    def __str__(self) -> str:
        return f"{self.name} {self.emoji}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        # Making this pub the default demotes the current default.
        with transaction.atomic():
            if self.is_default:
                Pub.objects.filter(is_default=True).exclude(pk=self.pk).update(is_default=False)
            super().save(*args, **kwargs)


class PubTable(models.Model):
    id = models.UUIDField(verbose_name="ID", primary_key=True, default=uuid.uuid4, editable=False)
    pub = models.ForeignKey(Pub, on_delete=models.PROTECT, related_name="tables")
    number = models.PositiveSmallIntegerField()
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                "pub",
                "number",
                name="unique_table_number_within_pub",
                violation_error_message="Another table has that number at that pub",
            )
        ]

    def __str__(self) -> str:
        return f"Table {self.number} @ {self.pub}"


class PubBlackoutPeriodQuerySet(models.QuerySet):
    def covering(self, day: date) -> PubBlackoutPeriodQuerySet:
        return self.filter(start_date__lte=day, end_date__gte=day)


PubBlackoutPeriodManager = models.Manager.from_queryset(PubBlackoutPeriodQuerySet)


class PubBlackoutPeriod(models.Model):
    """A span of dates, inclusive at both ends, during which pub events cannot be created."""

    id = models.UUIDField(verbose_name="ID", primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100)
    start_date = models.DateField()
    end_date = models.DateField()

    # Null when the blackout was created by a user who isn't linked to a person.
    created_by = models.ForeignKey("accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    objects = PubBlackoutPeriodManager()

    class Meta:
        ordering = ("start_date",)
        constraints = [
            models.CheckConstraint(
                condition=models.Q(start_date__lte=models.F("end_date")),
                name="blackout_start_not_after_end",
                violation_error_message="The start date must not be after the end date",
            )
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.start_date} to {self.end_date})"


def validate_not_in_blackout(timestamp: datetime) -> None:
    """Raise a ValidationError if pub events cannot be created at this time."""
    day = timezone.localdate(timestamp)
    if blackout := PubBlackoutPeriod.objects.covering(day).first():
        raise ValidationError(f"Pubs cannot be created on {day} because of the blackout period: {blackout.name}")


class PubEventQuerySet(models.QuerySet):
    def for_user(self, user: User) -> PubEventQuerySet:
        return self.all()

    def get_next(self, *, timestamp: datetime | None = None) -> PubEvent | None:
        if timestamp is None:
            timestamp = timezone.now()
        upcoming_pubs = PubEvent.objects.filter(timestamp__gte=timestamp).order_by("timestamp")
        return upcoming_pubs.first()


PubEventManager = models.Manager.from_queryset(PubEventQuerySet)


class PubEvent(models.Model):
    id = models.UUIDField(verbose_name="ID", primary_key=True, default=uuid.uuid4, editable=False)

    timestamp = models.DateTimeField("Timestamp of Event")
    pub = models.ForeignKey(Pub, on_delete=models.PROTECT, related_name="events")
    discord_id = models.BigIntegerField(verbose_name="Discord Scheduled Event ID", blank=True, null=True, unique=True)
    table = models.ForeignKey(PubTable, on_delete=models.PROTECT, blank=True, null=True, related_name="events")

    created_by = models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    objects = PubEventManager()

    # TODO: validate table is at pub

    class Meta:
        ordering = ("-timestamp",)

    def __str__(self) -> str:
        return f"Pub at {self.pub} on {self.timestamp.date()}"

    def clean(self) -> None:
        super().clean()
        # Only new events are checked, so existing events can still be edited.
        if self._state.adding and self.timestamp:
            validate_not_in_blackout(self.timestamp)

    @property
    def is_past(self) -> bool:
        return timezone.now().date() > self.timestamp.date()


class PubEventRSVPMethod(models.TextChoices):
    AUTO = "A", "AutoPub"
    DISCORD = "D", "Discord"
    MANUAL = "M", "Manual Entry"  # aka. criminals
    WEB = "W", "Web"
    TOMBSTONE = "T", "Tombstone"  # opted in to autopub but skipped


class PubEventRSVP(models.Model):
    id = models.UUIDField(verbose_name="ID", primary_key=True, default=uuid.uuid4, editable=False)

    person = models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="pub_event_rsvps")
    pub_event = models.ForeignKey(PubEvent, on_delete=models.CASCADE, related_name="pub_event_rsvps")
    is_attending = models.BooleanField()  # Can be false for an opt-out.
    method = models.CharField(max_length=1, choices=PubEventRSVPMethod)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("person", "pub_event"), name="one_rsvp_per_person_per_event"),
            models.CheckConstraint(
                check=(
                    models.Q(method=PubEventRSVPMethod.AUTO, is_attending=True)
                    | models.Q(method=PubEventRSVPMethod.DISCORD, is_attending=True)
                    | models.Q(method=PubEventRSVPMethod.MANUAL, is_attending=True)
                    | models.Q(method=PubEventRSVPMethod.WEB)
                    | models.Q(method=PubEventRSVPMethod.TOMBSTONE, is_attending=False)
                ),
                name="correct_value_for_method",
                violation_error_message="Invalid attendance value for RSVP method",
            ),
        ]

    def __str__(self) -> str:
        if self.is_attending:
            return f"{self.person} is attending {self.pub_event}"
        else:
            return f"{self.person} is not attending {self.pub_event}"


class PubEventBooking(models.Model):
    id = models.UUIDField(verbose_name="ID", primary_key=True, default=uuid.uuid4, editable=False)
    pub_event = models.OneToOneField(PubEvent, on_delete=models.CASCADE, related_name="booking")

    table_size = models.PositiveSmallIntegerField(verbose_name="Table size")

    created_by = models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def __str__(self) -> str:
        return f"Booking made for {self.pub_event}"


class PubEventExtraInfo(models.Model):
    id = models.UUIDField(verbose_name="ID", primary_key=True, default=uuid.uuid4, editable=False)
    pub_event = models.ForeignKey(PubEvent, on_delete=models.CASCADE, related_name="extra_info")

    info = models.JSONField()

    created_by = models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def __str__(self) -> str:
        return f"Extra info for {self.pub_event}: {self.formatted_info}"

    @property
    def formatted_info(self) -> str:
        return self.info["content"]


class PubEventAttendanceTombstone(models.Model):
    id = models.UUIDField(verbose_name="ID", primary_key=True, default=uuid.uuid4, editable=False)
    pub_event = models.ForeignKey(
        PubEvent, on_delete=models.CASCADE, related_name="attendance_tombstones", null=True, blank=True
    )
    person = models.ForeignKey("accounts.Person", on_delete=models.CASCADE, related_name="attendance_tombstones")
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("person",),
                condition=models.Q(pub_event__isnull=True),
                name="one_attendance_tombstone_per_person_for_next_pub",
            ),
            models.UniqueConstraint(
                fields=("person", "pub_event"),
                condition=models.Q(pub_event__isnull=False),
                name="one_attendance_tombstone_per_person_per_event",
                violation_error_message="There is already an attendance tombstone for this person at this event",
            ),
        ]

    def __str__(self) -> str:
        if self.pub_event:
            return f"Attendance tombstone for {self.person} at {self.pub_event}"
        else:
            return f"Attendance tombstone for {self.person} at the next pub"
