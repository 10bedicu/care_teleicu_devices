from datetime import timedelta

from django.utils import timezone
from django_filters import rest_framework as filters
from drf_spectacular.utils import extend_schema
from pydantic import BaseModel
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from care.emr.api.viewsets.base import EMRModelReadOnlyViewSet
from care.emr.models.device import Device
from care.security.authorization import AuthorizationController
from care.utils.shortcuts import get_object_or_404

from gateway_device.models import DeviceUptimeEvent
from gateway_device.settings import plugin_settings as settings
from gateway_device.spec import DeviceUptimeEventReadSpec

# The checker counts as stopped once a device's latest check is older than this
# many check intervals.
STALE_AFTER_INTERVALS = 2


class DeviceUptimeEventFilters(filters.FilterSet):
    # `timestamp_after` and `timestamp_before`, both inclusive.
    timestamp = filters.IsoDateTimeFromToRangeFilter()
    status = filters.CharFilter(field_name="status")


class CurrentUptimeResponse(BaseModel):
    event: dict | None
    stale: bool
    check_interval: int


class DeviceUptimeEventViewSet(EMRModelReadOnlyViewSet):
    database_model = DeviceUptimeEvent
    pydantic_read_model = DeviceUptimeEventReadSpec
    filterset_class = DeviceUptimeEventFilters
    filter_backends = [filters.DjangoFilterBackend]

    def get_device(self):
        return get_object_or_404(Device, external_id=self.kwargs["device_external_id"])

    def get_queryset(self):
        device = self.get_device()
        if not AuthorizationController.call(
            "can_read_device", self.request.user, device
        ):
            raise PermissionDenied("You do not have permission to access the device")
        return (
            DeviceUptimeEvent.objects.filter(device=device)
            .select_related("gateway")
            .order_by("-timestamp", "-id")
        )

    @extend_schema(
        description="The device's latest uptime event, and whether the uptime checker has stopped reporting on it.",
        responses={200: CurrentUptimeResponse},
    )
    @action(detail=False, methods=["GET"])
    def current(self, request, *args, **kwargs):
        interval = settings.CARE_TELEICU_UPTIME_CHECK_INTERVAL
        latest = self.get_queryset().first()
        stale = (
            latest is not None
            and latest.last_checked_at
            < timezone.now() - timedelta(seconds=interval * STALE_AFTER_INTERVALS)
        )
        return Response(
            {
                "event": self.serialize_list(latest) if latest else None,
                "stale": stale,
                "check_interval": interval,
            }
        )
