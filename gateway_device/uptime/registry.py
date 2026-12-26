from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from django.utils import timezone

from care.emr.models.device import Device

from gateway_device.models import UptimeStatus


@dataclass(frozen=True)
class CheckResult:
    status: UptimeStatus
    reason: str
    # When the check began: the timestamp a status change is recorded with.
    observed_at: datetime = field(default_factory=timezone.now)


# Checks every device of one care_type behind a gateway that answered its own
# health check. Receives an `UptimeGatewayClient` and returns a result for each
# device, keyed by `Device.id`.
DeviceTypeCheck = Callable[[object, list[Device]], dict[int, CheckResult]]


class UptimeCheckRegistry:
    """
    Device types reachable through a gateway register their uptime check here,
    from their app's `ready()`, so gateway_device never imports their code.
    """

    _checks: dict[str, DeviceTypeCheck] = {}

    @classmethod
    def register(cls, care_type: str, check: DeviceTypeCheck) -> None:
        cls._checks[care_type] = check

    @classmethod
    def get_checks(cls) -> dict[str, DeviceTypeCheck]:
        return dict(cls._checks)
