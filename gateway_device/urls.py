from gateway_device.viewsets.open_id import PublicJWKsView
from gateway_device.viewsets.uptime import DeviceUptimeEventViewSet
from rest_framework.routers import DefaultRouter

router = DefaultRouter()

router.register(
    r"devices/(?P<device_external_id>[^/.]+)/uptime_events",
    DeviceUptimeEventViewSet,
    basename="device-uptime-events",
)
router.register("", PublicJWKsView, basename="public-jwks")

urlpatterns = router.urls
