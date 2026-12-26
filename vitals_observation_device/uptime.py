from datetime import datetime, timedelta

import requests
from django.utils import timezone

from care.emr.models.device import Device

from gateway_device.models import UptimeStatus
from gateway_device.settings import plugin_settings as gateway_settings
from gateway_device.uptime.checks import UptimeGatewayClient, request_error_reason
from gateway_device.uptime.registry import CheckResult

# The gateway stamps each status snapshot with the minute it was taken in, so a
# snapshot can look up to a minute older than its data.
SNAPSHOT_TIME_GRACE = timedelta(seconds=60)


def latest_statuses(snapshots: list, since: datetime) -> dict[str, str]:
    """
    The newest status of each monitor address in the gateway's snapshots
    (`[{"time": "...Z", "status": {"<ip>": "up" | "down"}}]`) taken since `since`.
    """
    dated = []
    for snapshot in snapshots if isinstance(snapshots, list) else []:
        try:
            taken_at = datetime.fromisoformat(snapshot["time"])
        except (KeyError, TypeError, ValueError):
            continue
        if taken_at >= since and isinstance(snapshot.get("status"), dict):
            dated.append((taken_at, snapshot["status"]))

    statuses = {}
    for _, status in sorted(dated, key=lambda item: item[0]):
        statuses.update(status)
    return statuses


def check_vitals_monitors(
    client: UptimeGatewayClient, monitors: list[Device]
) -> dict[int, CheckResult]:
    """
    The gateway cannot reach a monitor on demand: it only sees whether the
    monitor's HL7 data keeps arriving. A monitor missing from every snapshot of
    the last check interval is down.
    """
    started = timezone.now()

    def for_all(status: UptimeStatus, reason: str) -> dict[int, CheckResult]:
        return {
            monitor.id: CheckResult(status, reason, observed_at=started)
            for monitor in monitors
        }

    # The gateway answered its health check, so a failure of this call says
    # nothing about the monitors themselves.
    try:
        response = client.get_response("/devices/status")
    except requests.RequestException as e:
        return for_all(UptimeStatus.unknown, request_error_reason(e))
    if response.status_code in (401, 403):
        return for_all(UptimeStatus.unknown, "gateway_auth")
    if response.status_code != 200:  # noqa: PLR2004
        return for_all(UptimeStatus.unknown, f"http_{response.status_code}")
    try:
        snapshots = response.json()
    except ValueError:
        return for_all(UptimeStatus.unknown, "invalid_response")

    window = timedelta(seconds=gateway_settings.CARE_TELEICU_UPTIME_CHECK_INTERVAL)
    statuses = latest_statuses(snapshots, since=started - window - SNAPSHOT_TIME_GRACE)

    results = {}
    for monitor in monitors:
        address = monitor.metadata.get("endpoint_address")
        if not address:
            status, reason = UptimeStatus.unknown, "not_configured"
        elif address not in statuses:
            status, reason = UptimeStatus.down, "no_data"
        elif statuses[address] == "up":
            status, reason = UptimeStatus.up, "ok"
        else:
            status, reason = UptimeStatus.down, "disconnected"
        results[monitor.id] = CheckResult(status, reason, observed_at=started)
    return results
