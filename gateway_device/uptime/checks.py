import logging
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta

import requests
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from care.emr.models.device import Device

from gateway_device.client import GatewayClient
from gateway_device.models import DeviceUptimeEvent, UptimeStatus
from gateway_device.settings import plugin_settings as settings
from gateway_device.uptime.registry import CheckResult, UptimeCheckRegistry

logger = logging.getLogger(__name__)

# Checks count as stopped once a device's latest check is older than this many
# check intervals.
STALE_AFTER_INTERVALS = 2


class UptimeGatewayClient(GatewayClient):
    """
    A gateway client for uptime checks: a shorter timeout, and the raw
    response, so a check can tell a timeout from an HTTP error.
    """

    def __init__(self, gateway: Device):
        super().__init__(gateway)
        self.timeout = settings.CARE_TELEICU_UPTIME_CHECK_TIMEOUT

    def get_response(self, endpoint: str, params=None) -> requests.Response:
        return requests.get(
            self._get_url(endpoint),
            params=params,
            headers=self._get_headers(),
            timeout=self.timeout,
        )


def request_error_reason(error: requests.RequestException) -> str:
    if isinstance(error, requests.Timeout):
        return "timeout"
    if isinstance(error, requests.ConnectionError):
        return "connection_error"
    return "request_error"


def device_result_from_response(response: requests.Response) -> CheckResult:
    """The status of a device that the gateway was asked to reach."""
    if response.status_code == 200:  # noqa: PLR2004
        return CheckResult(UptimeStatus.up, "ok")
    if response.status_code in (401, 403):
        # The gateway refused CARE's token, which says nothing about the device.
        return CheckResult(UptimeStatus.unknown, "gateway_auth")
    return CheckResult(UptimeStatus.down, f"http_{response.status_code}")


def check_with_retry(check: Callable[[], CheckResult]) -> CheckResult:
    """
    Runs `check`, and if it finds the device down, waits and runs it once more,
    so a single dropped request is not recorded as an outage. The result is
    stamped with the time the first try began.
    """
    started = timezone.now()
    result = check()
    delay = settings.CARE_TELEICU_UPTIME_RETRY_DELAY
    if result.status == UptimeStatus.down and delay > 0:
        time.sleep(delay)
        result = check()
    return replace(result, observed_at=started)


def check_gateway(client: UptimeGatewayClient) -> CheckResult:
    try:
        response = client.get_response("/health/status")
    except requests.RequestException as e:
        return CheckResult(UptimeStatus.down, request_error_reason(e))
    if response.status_code != 200:  # noqa: PLR2004
        # The gateway also answers 500 when its own database is down.
        return CheckResult(UptimeStatus.down, f"http_{response.status_code}")
    return CheckResult(UptimeStatus.up, "ok")


def get_devices_behind(gateway: Device, care_type: str) -> list[Device]:
    return list(
        Device.objects.filter(
            care_type=care_type,
            status="active",
            metadata__gateway=str(gateway.external_id),
        )
    )


def run_uptime_check(gateway: Device) -> None:
    """Checks a gateway and every device behind it, then records the results."""
    checks = UptimeCheckRegistry.get_checks()
    devices = {
        care_type: get_devices_behind(gateway, care_type) for care_type in checks
    }

    client = None
    try:
        client = UptimeGatewayClient(gateway)
    except ValidationError:
        gateway_result = CheckResult(UptimeStatus.unknown, "not_configured")
    else:
        gateway_result = check_with_retry(lambda: check_gateway(client))

    # (device, the gateway it was checked through, result)
    entries = [(gateway, None, gateway_result)]
    for care_type, check in checks.items():
        if not devices[care_type]:
            continue
        if gateway_result.status != UptimeStatus.up:
            # Nothing behind an unreachable gateway can be checked.
            results = {
                device.id: CheckResult(
                    UptimeStatus.unknown,
                    "gateway_down",
                    observed_at=gateway_result.observed_at,
                )
                for device in devices[care_type]
            }
        else:
            try:
                results = check(client, devices[care_type])
            except Exception:
                logger.exception(
                    "Uptime check of %s devices behind gateway %s failed",
                    care_type,
                    gateway.external_id,
                )
                continue
        entries.extend(
            (device, gateway, results[device.id])
            for device in devices[care_type]
            if device.id in results
        )

    record_results(entries)


def record_results(entries: list[tuple[Device, Device | None, CheckResult]]) -> None:
    """
    Adds a row for each device whose status changed, and moves
    `last_checked_at` forward on the latest row of every other device.

    When checks had stopped since a device's latest row, the time without
    checks is recorded as `unknown` (`not_checked`) first, so it isn't counted
    as the status the device had before.
    """
    checked_at = timezone.now()
    gap_before = checked_at - timedelta(
        seconds=settings.CARE_TELEICU_UPTIME_CHECK_INTERVAL * STALE_AFTER_INTERVALS
    )
    latest = {
        event.device_id: event
        for event in DeviceUptimeEvent.objects.filter(
            device_id__in=[device.id for device, _, _ in entries]
        )
        .order_by("device_id", "-timestamp", "-id")
        .distinct("device_id")
        .only("id", "device_id", "status", "last_checked_at")
    }

    unchanged, new_rows = [], []
    for device, gateway, result in entries:
        last = latest.get(device.id)
        if last and last.last_checked_at < gap_before:
            new_rows.append(
                DeviceUptimeEvent(
                    device=device,
                    gateway=gateway,
                    status=UptimeStatus.unknown,
                    reason="not_checked",
                    timestamp=last.last_checked_at,
                    last_checked_at=last.last_checked_at,
                )
            )
        elif last and last.status == result.status:
            unchanged.append(last.id)
            continue
        new_rows.append(
            DeviceUptimeEvent(
                device=device,
                gateway=gateway,
                status=result.status,
                reason=result.reason,
                timestamp=result.observed_at,
                last_checked_at=checked_at,
            )
        )

    with transaction.atomic():
        DeviceUptimeEvent.objects.filter(id__in=unchanged).update(
            last_checked_at=checked_at
        )
        DeviceUptimeEvent.objects.bulk_create(new_rows)
