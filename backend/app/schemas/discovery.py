from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr

DiscoveryMode = Literal["onvif", "hybrid", "hybrid_icmp"]
DeviceType = Literal["ip_camera", "nvr", "dvr", "video_encoder", "unknown"]
Registration = Literal["unknown", "new", "registered", "ambiguous"]


class StartDiscovery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_id: str = Field(min_length=1, max_length=40)
    range: str = Field(min_length=1, max_length=55)
    mode: DiscoveryMode = "hybrid"


class DiscoveryInterface(BaseModel):
    id: str
    name: str
    interface: str
    address: str
    detected_range: str | None
    approved_ranges: list[str]
    modes: list[DiscoveryMode]
    available: bool


class DiscoveryInterfaces(BaseModel):
    enabled: bool
    max_hosts: int
    interfaces: list[DiscoveryInterface]


class DiscoveryDevice(BaseModel):
    id: UUID
    ip: str
    mac: str | None = None
    manufacturer: str | None = None
    model: str | None = None
    serial: str | None = None
    device_type: DeviceType = "unknown"
    endpoint: str | None = None
    endpoint_uuid: str | None = None
    rtsp_port: int | None = None
    methods: list[str] = Field(default_factory=list)
    availability: Literal["reachable", "observed"] = "observed"
    authentication: Literal["unknown", "required", "verified", "failed"] = "unknown"
    registration: Registration = "unknown"
    verified: bool = False
    profiles: list["DiscoveryProfile"] = Field(default_factory=list)
    verification_message: str | None = None


class DiscoveryProfile(BaseModel):
    name: str
    rtsp_port: int | None = None


class DiscoveryStreamProfile(DiscoveryProfile):
    rtsp_port: int
    rtsp_path: str


class DiscoveryStreams(BaseModel):
    profiles: list[DiscoveryStreamProfile]
    message: str | None = None


class DiscoveryCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    username: SecretStr = Field(min_length=1, max_length=255)
    password: SecretStr = Field(min_length=1, max_length=255)


class VerifyDevice(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    id: UUID
    credentials: DiscoveryCredentials | None = None


class VerifyDevices(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    job_id: UUID
    credentials: DiscoveryCredentials | None = None
    devices: list[VerifyDevice] = Field(min_length=1, max_length=12)


class DiscoverySummary(BaseModel):
    total: int = 0
    cameras: int = 0
    recorders: int = 0
    registered: int = 0
    new: int = 0
    unverified: int = 0


class DiscoveryStatus(BaseModel):
    id: UUID
    scope_id: str
    state: Literal["queued", "running", "complete", "cancelled", "timed_out", "failed"]
    stage: str
    completed: int
    total: int
    elapsed_seconds: float
    revision: int
    verification_active: bool
    warnings: list[str]
    summary: DiscoverySummary


class DiscoveryPage(BaseModel):
    total: int
    offset: int
    revision: int
    devices: list[DiscoveryDevice]
