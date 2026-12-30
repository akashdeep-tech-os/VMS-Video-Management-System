import asyncio
from datetime import datetime, timezone
from ipaddress import IPv4Address, IPv4Network
from time import monotonic
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes import discovery
from app.core.config import DiscoveryScopeConfig, Settings
from app.core.database import Base
from app.core.deps import get_current_user
from app.models.camera import Camera
from app.models.user import User
from app.schemas.discovery import DiscoveryCredentials, DiscoveryDevice, DiscoveryStreamProfile
from app.services.discovery import policy, protocols, scanner, verification
from app.services.discovery.jobs import DiscoveryBusy, DiscoveryJobs, ScanJob


SCOPE = DiscoveryScopeConfig(id="yard", name="Yard", interface="eth1", address="10.5.0.1",
                             ranges=["10.5.0.0/24"], allow_http_verification=True, admin_ids=[8])
ADDRESS = IPv4Address("10.5.0.12")
INTERFACE = policy.Interface("eth1", IPv4Address("10.5.0.1"), IPv4Network("10.5.0.0/24"))
ENDPOINT = f"http://{ADDRESS}:80/onvif/device_service"


class NetworkEvidenceTests(unittest.TestCase):
    def test_interface_allowlist_and_neighbor_cache(self):
        self.assertEqual(policy.selected_interface(SCOPE, [INTERFACE]), INTERFACE)
        self.assertIsNone(policy.selected_interface(SCOPE, []))
        linux = "10.5.0.12 0x1 0x2 02:00:00:00:00:05 * eth1\n10.5.0.13 0x1 0x2 02:00:00:00:00:06 * eth2"
        windows = "10.5.0.12 02-00-00-00-00-05 dynamic\n10.5.0.13 ff-ff-ff-ff-ff-ff static"
        for sample, from_windows in [(linux, False), (windows, True)]:
            self.assertEqual(protocols.parse_neighbors(sample, INTERFACE, windows=from_windows),
                             {ADDRESS: "02:00:00:00:00:05"})

    def test_target_ranges_and_unsafe_endpoints(self):
        targets = policy.parse_range("10.5.0.0/24", SCOPE.ranges, 254)
        self.assertEqual(len(list(targets.addresses())), 254)
        for value in ["10.5.0.0/23", "10.5.0.13-10.5.0.12", "10.5.0.1-10.5.1.1", "10.5.0.1/24", "::1"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                policy.parse_range(value, SCOPE.ranges, 254)
        for value in ["127.0.0.1", "169.254.169.254", "239.0.0.1", "10.5.0.1", "10.5.0.254"]:
            self.assertFalse(policy.safe_target(IPv4Address(value), {INTERFACE.address}, [IPv4Network("10.5.0.254")]))
        self.assertEqual(policy.service_endpoint(ENDPOINT, ADDRESS, SCOPE), ENDPOINT)
        for url in [f"http://{ADDRESS}:81/onvif/device_service", f"http://u:p@{ADDRESS}/onvif/device_service",
                    f"http://{ADDRESS}/onvif/../admin", f"https://{ADDRESS}/onvif/device_service?redirect=1",
                    "http://169.254.169.254/onvif/device_service", "http://device.local/onvif/device_service"]:
            self.assertIsNone(policy.service_endpoint(url, ADDRESS, SCOPE))

    def test_onvif_probe_has_to_match_and_deduplicates(self):
        disc, addr = protocols.DISCOVERY_VERSIONS[0]
        message_id, endpoint_id = uuid4(), uuid4()
        response = f'''<s:Envelope xmlns:s="{protocols.SOAP}" xmlns:d="{disc}" xmlns:a="{addr}">
        <s:Header><a:RelatesTo>urn:uuid:{message_id}</a:RelatesTo><a:Action>{disc}/ProbeMatches</a:Action></s:Header>
        <s:Body><d:ProbeMatches><d:ProbeMatch><a:EndpointReference><a:Address>urn:uuid:{endpoint_id}</a:Address>
        </a:EndpointReference><d:Scopes>onvif://www.onvif.org/name/Fixture</d:Scopes>
        <d:XAddrs>http://127.0.0.1/onvif/device_service {ENDPOINT}</d:XAddrs></d:ProbeMatch></d:ProbeMatches></s:Body></s:Envelope>'''.encode()
        self.assertEqual(protocols.parse_probe_matches(response, ADDRESS, SCOPE, {(disc, addr): "other"}), [])
        self.assertIsNone(protocols.parse_xml(b"<!DOCTYPE x><x/>", 1000))
        match, = protocols.parse_probe_matches(response, ADDRESS, SCOPE, {(disc, addr): f"urn:uuid:{message_id}"})
        self.assertEqual(match.endpoint_uuid, str(endpoint_id))
        results = scanner.Results(12)
        results.observe(ADDRESS, "tcp", rtsp_port=554)
        results.observe(ADDRESS, "ws_discovery", endpoint=match.endpoint, endpoint_uuid=match.endpoint_uuid)
        results.observe(ADDRESS, "onvif", endpoint=ENDPOINT, verified=True)
        device, = results.devices
        self.assertEqual(device.methods, ["tcp", "ws_discovery", "onvif"])
        self.assertEqual(device.device_type, "unknown")
        self.assertEqual(device.rtsp_port, 554)


class DiscoveryJobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.jobs = DiscoveryJobs(Settings(_env_file=None, discovery_enabled=True, discovery_scopes=[SCOPE]))
        self.jobs.lease = unittest.mock.Mock()
        self.addAsyncCleanup(self.jobs.stop)

    async def test_cancellation_preserves_partial_results_and_owner(self):
        ready = asyncio.Event()
        cleaned = asyncio.Event()

        async def fake_scan(job, _):
            job.results.observe(ADDRESS, "tcp")
            ready.set()
            try:
                await asyncio.Future()
            finally:
                cleaned.set()

        targets = policy.parse_range(str(ADDRESS), SCOPE.ranges, 256)
        with patch("app.services.discovery.jobs.scan", fake_scan):
            job = self.jobs.submit(8, SCOPE, targets, "hybrid")
            await ready.wait()
            with self.assertRaises(DiscoveryBusy):
                self.jobs.submit(8, SCOPE, targets, "hybrid")
            self.assertIsNone(self.jobs.get(9, job.id))
            self.assertEqual(self.jobs.scopes_for(9), [])
            await self.jobs.cancel(job)
        self.assertTrue(cleaned.is_set())
        self.assertIsNone(self.jobs.active)
        self.assertEqual((job.state, job.status().summary.total), ("cancelled", 1))

    async def test_hybrid_concurrency_bound(self):
        configuration = Settings(_env_file=None, discovery_concurrency=3)
        addresses = list(policy.parse_range("10.5.0.1-10.5.0.20", SCOPE.ranges, 32).addresses())
        job = ScanJob(8, SCOPE, policy.Targets(int(addresses[0]), int(addresses[-1])), "hybrid", scanner.Results(32))
        active = peak = 0
        visited = []

        async def fake_probe(_job, _interface, address, *_):
            nonlocal active, peak
            visited.append(address)
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.001)
            active -= 1

        neighbor = addresses[-1]
        known_neighbors = {neighbor: "02:00:00:00:00:20"}
        with patch.object(scanner, "probe_address", fake_probe), patch.object(protocols, "neighbors", AsyncMock(return_value=known_neighbors)):
            await scanner.hybrid(job, configuration, INTERFACE, addresses)
        self.assertEqual(peak, 3)
        self.assertEqual(job.completed, len(addresses))
        self.assertEqual(visited[0], neighbor)

    async def test_windows_selector_loop_can_read_neighbors(self):
        args = ("arp.exe", "-a", "-N", str(INTERFACE.address))
        with patch.object(protocols.os, "name", "nt"), \
                patch.object(asyncio, "create_subprocess_exec", AsyncMock(side_effect=NotImplementedError)), \
                patch.object(protocols, "windows_command_result", return_value=b"neighbor output") as fallback:
            result = await protocols.command_result(args, 2, output=True)
        self.assertEqual(result, b"neighbor output")
        fallback.assert_called_once_with(args, 2, True)

    async def test_stable_registry_match_with_large_existing_inventory(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine)
        now = datetime.now(timezone.utc)
        with session.begin() as db:
            db.execute(Camera.__table__.insert(), [
                {"name": f"Fixture {index}", "ip_address": f"10.10.{index // 256}.{index % 256}",
                 "manufacturer": "Fixture vendor", "serial": f"S{index}", "created_at": now, "updated_at": now}
                for index in range(10000)
            ])
        with patch.object(scanner, "SessionLocal", session):
            self.assertEqual(scanner.registered_identities({"s9999"}), {("fixture vendor", "s9999"): 1})

    async def test_verification_parses_metadata_and_does_not_follow_unsafe_media_address(self):
        credentials = DiscoveryCredentials(username="operator", password="test-secret-sentinel")
        device = DiscoveryDevice(id=uuid4(), ip=str(ADDRESS), endpoint=ENDPOINT)
        calls = []

        def mock_device(request):
            self.assertEqual(request.url, httpx.URL(ENDPOINT))
            self.assertNotIn(b"test-secret-sentinel", request.content)
            action = request.headers["content-type"]
            calls.append(action)
            if action.endswith('/GetDeviceInformation"'):
                part = "<d:GetDeviceInformationResponse><d:Manufacturer>Fixture</d:Manufacturer><d:Model>Demo</d:Model></d:GetDeviceInformationResponse>"
            else:
                part = (f"<d:GetServicesResponse><d:Service><d:Namespace>{verification.MEDIA2}</d:Namespace>"
                        "<d:XAddr>http://127.0.0.1/onvif/media2</d:XAddr></d:Service></d:GetServicesResponse>")
            payload = f'<s:Envelope xmlns:s="{protocols.SOAP}" xmlns:d="{protocols.ONVIF_DEVICE}"><s:Body>{part}</s:Body></s:Envelope>'
            return httpx.Response(200, stream=httpx.ByteStream(payload.encode()))

        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_device)) as client:
            await verification.verify_one(client, device, SCOPE, credentials, 8)
        self.assertEqual((device.authentication, device.manufacturer), ("verified", "Fixture"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(device.profiles, [])

    async def test_media2_profiles_and_authentication_failure(self):
        credentials = DiscoveryCredentials(username="operator", password="fixture-secret")
        device = DiscoveryDevice(id=uuid4(), ip=str(ADDRESS), endpoint=ENDPOINT)
        media = verification.MEDIA2
        payloads = {
            "GetDeviceInformation": "<d:GetDeviceInformationResponse><d:Model>Fixture camera</d:Model></d:GetDeviceInformationResponse>",
            "GetServices": (f"<d:GetServicesResponse><d:Service><d:Namespace>{media}</d:Namespace>"
                            f"<d:XAddr>http://{ADDRESS}/onvif/media2</d:XAddr></d:Service></d:GetServicesResponse>"),
            "GetProfiles": '<m:GetProfilesResponse><m:Profiles token="p1"><m:Name>Main</m:Name></m:Profiles></m:GetProfilesResponse>',
            "GetStreamUri": (f"<m:GetStreamUriResponse><m:Uri>rtsp://operator:fixture-secret@{ADDRESS}:554/"
                             "live?channel=1&amp;subtype=0</m:Uri></m:GetStreamUriResponse>"),
        }

        def response(request):
            command = request.headers["content-type"].split("/")[-1].strip('"')
            self.assertEqual(request.url.host, str(ADDRESS))
            payload = (f'<s:Envelope xmlns:s="{protocols.SOAP}" xmlns:d="{protocols.ONVIF_DEVICE}" xmlns:m="{media}">'
                       f"<s:Body>{payloads[command]}</s:Body></s:Envelope>")
            return httpx.Response(200, stream=httpx.ByteStream(payload.encode()))

        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            await verification.verify_one(client, device, SCOPE, credentials, 8)
            self.assertNotIn("rtsp_path", device.profiles[0].model_dump())
            profiles = await verification.verify_one(client, device, SCOPE, credentials, 8, include_streams=True)
            self.assertEqual([profile.model_dump() for profile in profiles], [
                {"name": "Main", "rtsp_port": 554, "rtsp_path": "/live?channel=1&subtype=0"},
            ])
            for uri in (f"rtsp://{ADDRESS}:554/live?token=private", f"rtsp://{ADDRESS}:8554/live",
                        "rtsp://10.5.0.13:554/live", f"rtsp://{ADDRESS}:554/fixture-secret/live"):
                payloads["GetStreamUri"] = f"<m:GetStreamUriResponse><m:Uri>{uri}</m:Uri></m:GetStreamUriResponse>"
                self.assertEqual(await verification.verify_one(client, device, SCOPE, credentials, 8, include_streams=True), [])
        self.assertEqual([(profile.name, profile.rtsp_port) for profile in device.profiles], [("Main", 554)])
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(401, stream=httpx.ByteStream(b"")))) as client:
            await verification.verify_one(client, device, SCOPE, credentials, 8)
        self.assertEqual(device.authentication, "failed")
        self.assertEqual(device.profiles, [])

    async def test_stream_detection_uses_trusted_https_when_discovery_advertised_http(self):
        scope = SCOPE.model_copy(update={"allow_http_verification": False, "https_ports": [443, 8443]})
        credentials = DiscoveryCredentials(username="operator", password="fixture-secret")
        device = DiscoveryDevice(id=uuid4(), ip=str(ADDRESS), endpoint=ENDPOINT)
        authenticated_ports = []
        profile = DiscoveryStreamProfile(name="Main", rtsp_port=554, rtsp_path="/live")

        def mock_device(request):
            self.assertEqual((request.url.scheme, request.url.host, request.url.path),
                             ("https", str(ADDRESS), "/onvif/device_service"))
            if b"GetSystemDateAndTime" in request.content:
                self.assertNotIn(b"UsernameToken", request.content)
                if request.url.port != 8443:
                    raise httpx.ConnectError("Fixture TLS connection failed", request=request)
                operation = "GetSystemDateAndTime"
            else:
                self.assertIn(b"UsernameToken", request.content)
                authenticated_ports.append(request.url.port)
                operation = "GetDeviceInformation"
            part = f"<d:{operation}Response/>"
            body = (f'<s:Envelope xmlns:s="{protocols.SOAP}" xmlns:d="{protocols.ONVIF_DEVICE}">'
                    f"<s:Body>{part}</s:Body></s:Envelope>")
            return httpx.Response(200, stream=httpx.ByteStream(body.encode()))

        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_device)) as client:
            with patch.object(verification, "stream_profiles", AsyncMock(return_value=([], [profile]))):
                streams = await verification.verify_one(client, device, scope, credentials, 8, include_streams=True)
        self.assertEqual(streams, [profile])
        self.assertEqual(authenticated_ports, [8443])

    async def test_stream_detection_does_not_send_credentials_when_approved_https_is_unavailable(self):
        scope = SCOPE.model_copy(update={"allow_http_verification": False})
        credentials = DiscoveryCredentials(username="operator", password="fixture-secret")
        device = DiscoveryDevice(id=uuid4(), ip=str(ADDRESS), endpoint=ENDPOINT)
        requested = []

        def mock_device(request):
            requested.append(request.url)
            self.assertNotIn(b"UsernameToken", request.content)
            raise httpx.ConnectError("Fixture HTTPS port refused the connection", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_device)) as client:
            streams = await verification.verify_one(client, device, scope, credentials, 8, include_streams=True)
        self.assertEqual(streams, [])
        self.assertEqual(requested, [httpx.URL(f"https://{ADDRESS}/onvif/device_service")])
        self.assertIn("No trusted HTTPS ONVIF service responded", device.verification_message)
        self.assertIn("443", device.verification_message)


class DiscoveryApiTests(unittest.TestCase):
    def setUp(self):
        self.app = FastAPI()
        self.app.include_router(discovery.router)
        self.jobs = DiscoveryJobs(Settings(_env_file=None, discovery_scopes=[SCOPE]))
        self.job = ScanJob(8, SCOPE, policy.Targets(int(ADDRESS), int(ADDRESS)), "hybrid", scanner.Results(32))
        self.job.ended = monotonic()
        self.job.results.observe(ADDRESS, "onvif", endpoint=ENDPOINT)
        self.jobs.jobs[self.job.id] = self.job
        patcher = patch.object(discovery, "discovery_jobs", self.jobs)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def actor(self, actor_id, role):
        self.app.dependency_overrides[get_current_user] = lambda: User(id=actor_id, role=role, active=True)

    def test_routes_are_admin_only_and_jobs_are_owner_bound(self):
        status_url = f"/discovery/jobs/{self.job.id}"
        self.assertEqual(self.client.get(status_url).status_code, 401)
        self.actor(8, "USER")
        self.assertEqual(self.client.get(status_url).status_code, 403)
        self.actor(9, "ADMIN")
        self.assertEqual(self.client.get(status_url).status_code, 404)
        self.actor(8, "ADMIN")
        self.assertEqual(self.client.get(status_url).status_code, 200)
        page = self.client.get(f"{status_url}/results?search=10.5.0.12").json()
        self.assertEqual(page["total"], 1)

    def test_invalid_credentials_are_never_echoed(self):
        self.actor(8, "ADMIN")
        bad = {"job_id": str(self.job.id), "credentials": {"password": {"secret": "fixture-sensitive"}},
               "devices": [{"id": str(self.job.results.devices[0].id)}]}
        response = self.client.post("/discovery/devices/verify", json=bad)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("fixture-sensitive", response.text)

    def test_stream_detection_requires_the_job_owner_and_keeps_paths_out_of_inventory(self):
        device = self.job.results.devices[0]
        payload = {"job_id": str(self.job.id), "devices": [{"id": str(device.id)}],
                   "credentials": {"username": "operator", "password": "fixture-secret"}}

        def complete_lookup(job, requested, *, include_streams):
            self.assertIs(job, self.job)
            self.assertTrue(include_streams)
            self.assertIs(requested[0][0], device)
            result = asyncio.get_running_loop().create_future()
            result.set_result([DiscoveryStreamProfile(name="Main", rtsp_port=554, rtsp_path="/live")])
            return result

        url = "/discovery/devices/stream-profiles"
        with patch.object(self.jobs, "verify", side_effect=complete_lookup) as run_lookup:
            self.actor(9, "ADMIN")
            self.assertEqual(self.client.post(url, json=payload).status_code, 404)
            run_lookup.assert_not_called()
            self.actor(8, "ADMIN")
            response = self.client.post(url, json=payload)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["profiles"], [{"name": "Main", "rtsp_port": 554, "rtsp_path": "/live"}])
            self.assertNotIn("fixture-secret", response.text)
            inventory = self.client.get(f"/discovery/jobs/{self.job.id}/results")
            self.assertNotIn("rtsp_path", inventory.text)
