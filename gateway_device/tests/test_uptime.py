from datetime import timedelta
from unittest import mock
from urllib.parse import urlparse

import requests
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from care.emr.models.device import Device
from care.security.permissions.device import DevicePermissions
from care.utils.tests.base import CareAPITestBase

from gateway_device.models import DeviceUptimeEvent, UptimeStatus
from gateway_device.tasks.uptime import cleanup_uptime_events
from gateway_device.uptime.checks import run_uptime_check

NO_RETRY = {"gateway_device": {"CARE_TELEICU_UPTIME_RETRY_DELAY": 0}}


def response(status_code=200, body=None):
    fake = mock.Mock(status_code=status_code)
    fake.json.return_value = {} if body is None else body
    return fake


class FakeGateway:
    """
    Stands in for `requests.get` to a gateway. `routes` maps a path, or a
    (path, camera hostname) pair, to a response, an exception, or a list of
    them to answer successive calls with.
    """

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url, params=None, headers=None, timeout=None):
        path = urlparse(url).path
        self.calls.append(path)
        key = (path, (params or {}).get("hostname"))
        outcome = self.routes[key] if key in self.routes else self.routes[path]
        if isinstance(outcome, list):
            outcome = outcome.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def snapshot(minutes_ago, statuses):
    taken_at = (timezone.now() - timedelta(minutes=minutes_ago)).replace(
        second=0, microsecond=0
    )
    return {"time": taken_at.strftime("%Y-%m-%dT%H:%M:00.000Z"), "status": statuses}


@override_settings(PLUGIN_CONFIGS=NO_RETRY)
class UptimeCheckTest(CareAPITestBase):
    def setUp(self):
        self.user = self.create_user()
        self.facility = self.create_facility(user=self.user)
        self.gateway = self.create_device(
            "gateway", {"endpoint_address": "gateway.test", "insecure": False}
        )
        self.camera = self.create_device(
            "camera",
            {
                "gateway": str(self.gateway.external_id),
                "endpoint_address": "10.0.0.2",
                "username": "admin",
                "password": "secret",
            },
        )
        self.monitor = self.create_device(
            "vitals-observation",
            {
                "type": "HL7-Monitor",
                "gateway": str(self.gateway.external_id),
                "endpoint_address": "10.0.0.3",
            },
        )

    def create_device(self, care_type, metadata, status="active"):
        return Device.objects.create(
            facility=self.facility,
            care_type=care_type,
            status=status,
            availability_status="available",
            registered_name=care_type,
            metadata=metadata,
        )

    def all_up_routes(self):
        return {
            "/health/status": response(body={"server": True, "database": True}),
            "/status": response(),
            "/devices/status": response(body=[snapshot(1, {"10.0.0.3": "up"})]),
        }

    def run_check(self, routes):
        gateway = FakeGateway(routes)
        with mock.patch("gateway_device.uptime.checks.requests.get", gateway):
            run_uptime_check(self.gateway)
        return gateway

    def events(self, device):
        return list(
            DeviceUptimeEvent.objects.filter(device=device).order_by("timestamp", "id")
        )

    def test_first_run_records_each_device(self):
        self.run_check(self.all_up_routes())

        for device in (self.gateway, self.camera, self.monitor):
            [event] = self.events(device)
            self.assertEqual(event.status, UptimeStatus.up)
            self.assertEqual(event.reason, "ok")
        self.assertIsNone(self.events(self.gateway)[0].gateway)
        self.assertEqual(self.events(self.camera)[0].gateway, self.gateway)

    def test_unchanged_status_only_moves_last_checked_at(self):
        self.run_check(self.all_up_routes())
        [first] = self.events(self.camera)

        self.run_check(self.all_up_routes())

        [event] = self.events(self.camera)
        self.assertEqual(event.id, first.id)
        self.assertEqual(event.timestamp, first.timestamp)
        self.assertGreater(event.last_checked_at, first.last_checked_at)
        self.assertEqual(DeviceUptimeEvent.objects.count(), 3)

    def test_checks_resuming_after_a_gap_record_it_as_not_checked(self):
        self.run_check(self.all_up_routes())
        stopped_at = timezone.now() - timedelta(hours=3)
        DeviceUptimeEvent.objects.update(
            timestamp=stopped_at - timedelta(hours=1), last_checked_at=stopped_at
        )

        self.run_check(self.all_up_routes())

        events = self.events(self.camera)
        self.assertEqual(
            [(e.status, e.reason) for e in events],
            [("up", "ok"), ("unknown", "not_checked"), ("up", "ok")],
        )
        self.assertEqual(events[1].timestamp, stopped_at)
        self.assertGreater(events[2].timestamp, stopped_at)
        self.assertEqual(len(self.events(self.gateway)), 3)

    def test_status_change_adds_a_row(self):
        self.run_check(self.all_up_routes())

        routes = self.all_up_routes()
        routes["/status"] = response(504)
        self.run_check(routes)

        statuses = [(e.status, e.reason) for e in self.events(self.camera)]
        self.assertEqual(statuses, [("up", "ok"), ("down", "http_504")])
        self.assertEqual(len(self.events(self.gateway)), 1)

    def test_unreachable_gateway_makes_its_devices_unknown(self):
        gateway = self.run_check(
            {"/health/status": requests.ConnectionError("refused")}
        )

        [gateway_event] = self.events(self.gateway)
        self.assertEqual(
            (gateway_event.status, gateway_event.reason), ("down", "connection_error")
        )
        for device in (self.camera, self.monitor):
            [event] = self.events(device)
            self.assertEqual((event.status, event.reason), ("unknown", "gateway_down"))
        self.assertEqual(gateway.calls, ["/health/status"])

    def test_timeout_is_down(self):
        routes = self.all_up_routes()
        routes["/status"] = requests.Timeout()
        self.run_check(routes)

        [event] = self.events(self.camera)
        self.assertEqual((event.status, event.reason), ("down", "timeout"))

    def test_refused_token_is_unknown(self):
        routes = self.all_up_routes()
        routes["/status"] = response(401)
        self.run_check(routes)

        [event] = self.events(self.camera)
        self.assertEqual((event.status, event.reason), ("unknown", "gateway_auth"))

    @override_settings(
        PLUGIN_CONFIGS={"gateway_device": {"CARE_TELEICU_UPTIME_RETRY_DELAY": 5}}
    )
    def test_retry_hides_a_single_failure(self):
        routes = self.all_up_routes()
        routes["/status"] = [response(504), response(200)]
        with mock.patch("gateway_device.uptime.checks.time.sleep") as sleep:
            self.run_check(routes)

        sleep.assert_called_once_with(5)
        [event] = self.events(self.camera)
        self.assertEqual(event.status, UptimeStatus.up)

    @override_settings(
        PLUGIN_CONFIGS={"gateway_device": {"CARE_TELEICU_UPTIME_RETRY_DELAY": 5}}
    )
    def test_retry_records_down_with_the_first_failure_time(self):
        routes = self.all_up_routes()
        routes["/status"] = [response(504), response(504)]
        before = timezone.now()
        with mock.patch("gateway_device.uptime.checks.time.sleep"):
            self.run_check(routes)

        [event] = self.events(self.camera)
        self.assertEqual((event.status, event.reason), ("down", "http_504"))
        self.assertGreaterEqual(event.timestamp, before)
        self.assertLessEqual(event.timestamp, event.last_checked_at)

    def test_monitor_without_data_in_the_last_interval_is_down(self):
        routes = self.all_up_routes()
        routes["/devices/status"] = response(body=[snapshot(30, {"10.0.0.3": "up"})])
        self.run_check(routes)

        [event] = self.events(self.monitor)
        self.assertEqual((event.status, event.reason), ("down", "no_data"))

    def test_monitor_uses_its_newest_snapshot(self):
        routes = self.all_up_routes()
        routes["/devices/status"] = response(
            body=[snapshot(1, {"10.0.0.3": "down"}), snapshot(3, {"10.0.0.3": "up"})]
        )
        self.run_check(routes)

        [event] = self.events(self.monitor)
        self.assertEqual((event.status, event.reason), ("down", "disconnected"))

    def test_inactive_and_unlinked_devices_are_not_checked(self):
        inactive = self.create_device(
            "camera",
            {"gateway": str(self.gateway.external_id), "endpoint_address": "10.0.0.9"},
            status="inactive",
        )
        unlinked = self.create_device("camera", {"endpoint_address": "10.0.0.8"})
        self.run_check(self.all_up_routes())

        self.assertEqual(self.events(inactive), [])
        self.assertEqual(self.events(unlinked), [])

    def test_camera_without_credentials_is_unknown(self):
        self.camera.metadata["password"] = None
        self.camera.save()
        self.run_check(self.all_up_routes())

        [event] = self.events(self.camera)
        self.assertEqual((event.status, event.reason), ("unknown", "not_configured"))


class UptimeCleanupTest(CareAPITestBase):
    def setUp(self):
        self.facility = self.create_facility(user=self.create_user())
        self.device = Device.objects.create(
            facility=self.facility,
            care_type="camera",
            status="active",
            availability_status="available",
            metadata={},
        )
        self.other_device = Device.objects.create(
            facility=self.facility,
            care_type="camera",
            status="active",
            availability_status="available",
            metadata={},
        )

    def add_event(self, device, days_ago, status):
        moment = timezone.now() - timedelta(days=days_ago)
        return DeviceUptimeEvent.objects.create(
            device=device, status=status, timestamp=moment, last_checked_at=moment
        )

    @override_settings(
        PLUGIN_CONFIGS={"gateway_device": {"CARE_TELEICU_UPTIME_RETENTION_DAYS": 365}}
    )
    def test_deletes_old_events_but_keeps_the_boundary_row(self):
        oldest = self.add_event(self.device, 400, "up")
        boundary = self.add_event(self.device, 380, "down")
        recent = self.add_event(self.device, 10, "up")
        only_event = self.add_event(self.other_device, 500, "up")

        cleanup_uptime_events()

        remaining = set(DeviceUptimeEvent.objects.values_list("id", flat=True))
        self.assertEqual(remaining, {boundary.id, recent.id, only_event.id})
        self.assertNotIn(oldest.id, remaining)


class UptimeEventApiTest(CareAPITestBase):
    def setUp(self):
        self.user = self.create_user()
        self.facility = self.create_facility(user=self.user)
        self.device = Device.objects.create(
            facility=self.facility,
            care_type="camera",
            status="active",
            availability_status="available",
            metadata={},
        )
        self.client.force_authenticate(user=self.user)

    def url(self, name="device-uptime-events-list"):
        return reverse(name, kwargs={"device_external_id": self.device.external_id})

    def add_permission(self):
        role = self.create_role_with_permissions(
            [DevicePermissions.can_list_devices.name]
        )
        self.attach_role_facility_organization_user(
            self.facility.default_internal_organization, self.user, role
        )

    def add_event(self, status, minutes_ago, checked_minutes_ago=None):
        moment = timezone.now() - timedelta(minutes=minutes_ago)
        checked = timezone.now() - timedelta(
            minutes=minutes_ago if checked_minutes_ago is None else checked_minutes_ago
        )
        return DeviceUptimeEvent.objects.create(
            device=self.device, status=status, timestamp=moment, last_checked_at=checked
        )

    def test_list_needs_permission_to_read_the_device(self):
        self.add_event("up", 60)
        self.assertEqual(self.client.get(self.url()).status_code, 403)

        self.add_permission()
        result = self.client.get(self.url())
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["count"], 1)

    def test_list_is_newest_first_and_filters_by_time(self):
        self.add_permission()
        older = self.add_event("up", 120)
        newer = self.add_event("down", 30)

        results = self.client.get(self.url()).json()["results"]
        self.assertEqual(
            [r["id"] for r in results], [str(newer.external_id), str(older.external_id)]
        )

        after = (timezone.now() - timedelta(minutes=60)).isoformat()
        results = self.client.get(self.url(), {"timestamp_after": after}).json()[
            "results"
        ]
        self.assertEqual([r["id"] for r in results], [str(newer.external_id)])

    @override_settings(
        PLUGIN_CONFIGS={"gateway_device": {"CARE_TELEICU_UPTIME_CHECK_INTERVAL": 300}}
    )
    def test_current_reports_a_stopped_checker(self):
        self.add_permission()
        self.add_event("up", 120, checked_minutes_ago=2)
        current = self.client.get(self.url("device-uptime-events-current")).json()
        self.assertEqual(current["event"]["status"], "up")
        self.assertFalse(current["stale"])
        self.assertEqual(current["check_interval"], 300)

        DeviceUptimeEvent.objects.update(
            last_checked_at=timezone.now() - timedelta(minutes=11)
        )
        current = self.client.get(self.url("device-uptime-events-current")).json()
        self.assertTrue(current["stale"])

    def test_current_without_events(self):
        self.add_permission()
        current = self.client.get(self.url("device-uptime-events-current")).json()
        self.assertEqual(
            current, {"event": None, "stale": False, "check_interval": 300}
        )
