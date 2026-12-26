from concurrent.futures import ThreadPoolExecutor

import requests

from care.emr.models.device import Device

from gateway_device.models import UptimeStatus
from gateway_device.uptime.checks import (
    UptimeGatewayClient,
    check_with_retry,
    device_result_from_response,
    request_error_reason,
)
from gateway_device.uptime.registry import CheckResult

# Cameras behind one gateway checked at the same time.
MAX_PARALLEL_CHECKS = 8


def check_camera(client: UptimeGatewayClient, camera: Device) -> CheckResult:
    metadata = camera.metadata
    # The same request the camera's get_status action makes.
    params = {
        "hostname": metadata.get("endpoint_address"),
        "port": 80,
        "username": metadata.get("username"),
        "password": metadata.get("password"),
    }
    if any(value is None for value in params.values()):
        return CheckResult(UptimeStatus.unknown, "not_configured")

    def attempt() -> CheckResult:
        try:
            response = client.get_response("/status", params)
        except requests.RequestException as e:
            return CheckResult(UptimeStatus.down, request_error_reason(e))
        return device_result_from_response(response)

    return check_with_retry(attempt)


def check_cameras(
    client: UptimeGatewayClient, cameras: list[Device]
) -> dict[int, CheckResult]:
    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_CHECKS) as pool:
        results = pool.map(lambda camera: check_camera(client, camera), cameras)
        return {
            camera.id: result for camera, result in zip(cameras, results, strict=True)
        }
