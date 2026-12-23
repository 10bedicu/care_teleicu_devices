from celery import Celery, current_app

from gateway_device.settings import plugin_settings as settings
from gateway_device.tasks.uptime import (
    check_device_uptime,
    check_gateway_uptime,  # noqa: F401
    cleanup_uptime_events,
)


@current_app.on_after_finalize.connect
def setup_periodic_tasks(sender: Celery, **kwargs):
    if settings.CARE_TELEICU_UPTIME_MONITORING_ENABLED:
        sender.add_periodic_task(
            settings.CARE_TELEICU_UPTIME_CHECK_INTERVAL,
            check_device_uptime.s(),
            name="teleicu_device_uptime_check",
        )

    if settings.CARE_TELEICU_UPTIME_CLEANUP_ENABLED:
        sender.add_periodic_task(
            settings.CARE_TELEICU_UPTIME_CLEANUP_INTERVAL,
            cleanup_uptime_events.s(),
            name="teleicu_device_uptime_cleanup",
        )
