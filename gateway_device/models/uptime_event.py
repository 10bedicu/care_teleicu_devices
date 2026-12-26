from django.db import models

from care.emr.models.base import EMRBaseModel


class UptimeStatus(models.TextChoices):
    up = "up"
    down = "down"
    unknown = "unknown"


class DeviceUptimeEvent(EMRBaseModel):
    """
    A change in the reachability of a gateway, camera or vitals monitor, as seen
    by the uptime checker.

    A row is added only when a device's status differs from its latest row.
    Each check that finds the same status again moves `last_checked_at` forward
    on that latest row, so a checker that stopped running can be told apart
    from a device that stayed up.
    """

    device = models.ForeignKey(
        "emr.Device", on_delete=models.CASCADE, related_name="uptime_events"
    )
    # The gateway the device was checked through; empty on a gateway's own rows.
    gateway = models.ForeignKey(
        "emr.Device",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    status = models.CharField(max_length=16, choices=UptimeStatus.choices)
    reason = models.CharField(max_length=32, blank=True, default="")
    timestamp = models.DateTimeField()
    last_checked_at = models.DateTimeField()

    class Meta:
        indexes = [
            models.Index(
                fields=["device", "-timestamp"], name="uptime_event_device_ts_idx"
            ),
            models.Index(fields=["timestamp"], name="uptime_event_ts_idx"),
        ]
