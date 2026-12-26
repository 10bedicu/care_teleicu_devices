from datetime import datetime

from gateway_device.models import DeviceUptimeEvent, UptimeStatus
from gateway_device.utils import validate_endpoint_address
from pydantic import UUID4, BaseModel, field_validator

from care.emr.resources.base import EMRResource
from care.emr.resources.device.spec import DeviceListSpec


class GatewayDeviceReadSpec(DeviceListSpec):
    pass


class GatewayDeviceMetadataReadSpec(BaseModel):
    endpoint_address: str | None = None
    insecure: bool | None = False


class GatewayDeviceMetadataWriteSpec(BaseModel):
    endpoint_address: str | None = None
    insecure: bool = False

    @field_validator("endpoint_address", mode="before")
    @classmethod
    def validate_endpoint_address(cls, value):
        if value is None:
            return None
        return validate_endpoint_address(value)


class DeviceUptimeEventReadSpec(EMRResource):
    __model__ = DeviceUptimeEvent
    __exclude__ = ["device", "gateway"]

    id: UUID4 | None = None
    status: UptimeStatus
    reason: str
    timestamp: datetime
    last_checked_at: datetime
    gateway: dict | None = None

    @classmethod
    def perform_extra_serialization(cls, mapping, obj):
        mapping["id"] = obj.external_id
        mapping["gateway"] = None
        if obj.gateway:
            mapping["gateway"] = {
                "id": str(obj.gateway.external_id),
                "registered_name": obj.gateway.registered_name,
                "user_friendly_name": obj.gateway.user_friendly_name,
            }
