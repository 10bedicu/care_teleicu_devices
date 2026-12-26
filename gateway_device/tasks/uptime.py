from datetime import timedelta
from logging import Logger

from celery import shared_task
from celery.utils.log import get_task_logger
from django.core.cache import cache
from django.utils import timezone

from care.emr.models.device import Device

from gateway_device.models import DeviceUptimeEvent
from gateway_device.settings import plugin_settings as settings
from gateway_device.uptime.checks import run_uptime_check

logger: Logger = get_task_logger(__name__)

CLEANUP_BATCH_SIZE = 5000


def gateway_lock_key(gateway_id: int) -> str:
    return f"teleicu_device_uptime_check:{gateway_id}"


@shared_task
def check_device_uptime():
    """Queues one uptime check for each active gateway."""
    interval = settings.CARE_TELEICU_UPTIME_CHECK_INTERVAL
    gateway_ids = Device.objects.filter(
        care_type="gateway", status="active"
    ).values_list("id", flat=True)
    for gateway_id in gateway_ids:
        # A check still queued when the next run starts is dropped.
        check_gateway_uptime.apply_async((gateway_id,), expires=interval)


@shared_task
def check_gateway_uptime(gateway_id: int):
    """Checks one gateway and the devices behind it."""
    gateway = Device.objects.filter(
        id=gateway_id, care_type="gateway", status="active"
    ).first()
    if gateway is None:
        return

    # Skip the run if this gateway's last one has not finished yet.
    lock_key = gateway_lock_key(gateway_id)
    if not cache.add(
        lock_key, True, timeout=settings.CARE_TELEICU_UPTIME_CHECK_INTERVAL
    ):
        logger.info("Uptime check of gateway %s is still running", gateway.external_id)
        return
    try:
        run_uptime_check(gateway)
    finally:
        cache.delete(lock_key)


@shared_task
def cleanup_uptime_events():
    """
    Permanently deletes uptime events older than the retention period. Each
    device keeps its newest event from before the cutoff, which gives its status
    at the start of the kept window.
    """
    cutoff = timezone.now() - timedelta(
        days=settings.CARE_TELEICU_UPTIME_RETENTION_DAYS
    )
    old_events = DeviceUptimeEvent.objects.filter(timestamp__lt=cutoff)
    kept_ids = list(
        old_events.order_by("device_id", "-timestamp", "-id")
        .distinct("device_id")
        .values_list("id", flat=True)
    )
    to_delete = old_events.exclude(id__in=kept_ids)

    deleted = 0
    while batch := list(to_delete.values_list("id", flat=True)[:CLEANUP_BATCH_SIZE]):
        deleted += DeviceUptimeEvent.objects.filter(id__in=batch).delete()[0]
    logger.info("Deleted %s uptime events older than %s", deleted, cutoff)
