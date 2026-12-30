import asyncio
from dataclasses import dataclass, field
from ipaddress import IPv4Address
import logging
import os
from pathlib import Path
from tempfile import gettempdir
from time import monotonic
from uuid import UUID, uuid4

from app.core.config import DiscoveryScopeConfig, Settings, settings
from app.core.database import SessionLocal
from app.core.rbac import ROLE_ADMIN
from app.models.user import User
from app.schemas.discovery import DiscoveryMode, DiscoveryStatus
from app.services.discovery import policy, protocols, verification
from app.services.discovery.policy import Targets
from app.services.discovery.scanner import Results, mark_registered, scan

audit = logging.getLogger("app.audit.discovery")


class DiscoveryUnavailable(Exception):
    pass


class DiscoveryBusy(Exception):
    pass


class DiscoveryRateLimit(Exception):
    pass


def active_admin(actor_id: int) -> bool:
    with SessionLocal() as db:
        account = db.get(User, actor_id)
        return bool(account and account.active and account.role == ROLE_ADMIN)


@dataclass
class ScanJob:
    actor_id: int
    scope: DiscoveryScopeConfig
    targets: Targets
    mode: DiscoveryMode
    results: Results
    id: UUID = field(default_factory=uuid4)
    started: float = field(default_factory=monotonic)
    ended: float | None = None
    state: str = "queued"
    stage: str = "Waiting for worker"
    completed: int = 0
    total: int = 0
    warnings: list[str] = field(default_factory=list)
    task: asyncio.Task | None = None
    verification_active: bool = False

    def status(self) -> DiscoveryStatus:
        return DiscoveryStatus(
            id=self.id, scope_id=self.scope.id, state=self.state, stage=self.stage,
            completed=self.completed, total=self.total, elapsed_seconds=max(0, (self.ended or monotonic()) - self.started),
            revision=self.results.revision, verification_active=self.verification_active,
            warnings=self.warnings, summary=self.results.summary(),
        )


def worker_lock():
    """Fail closed if another API process on this host already owns discovery."""
    file = (Path(gettempdir()) / "evms-discovery-worker.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        file.close()
        raise
    return file


class DiscoveryJobs:
    MAX_HISTORY = 6

    def __init__(self, configuration: Settings):
        self.settings = configuration
        self.jobs: dict[UUID, ScanJob] = {}
        self.active: ScanJob | None = None
        self.last_admitted: float | None = None
        self.last_verification: float | None = None
        self.verification_task: asyncio.Task | None = None
        self.schedule_task: asyncio.Task | None = None
        self.lease = None

    @property
    def available(self):
        return self.settings.discovery_enabled and self.lease is not None

    def start(self):
        if self.available or not self.settings.discovery_enabled or not self.settings.discovery_scopes:
            return
        ids = [scope.id for scope in self.settings.discovery_scopes]
        if len(ids) != len(set(ids)):
            audit.error("discovery_disabled reason=duplicate_scope_ids")
            return
        try:
            self.lease = worker_lock()
        except OSError:
            audit.error("discovery_disabled reason=worker_lock_unavailable")
        if self.available and self.settings.discovery_schedule:
            self.schedule_task = asyncio.create_task(self.run_schedule(), name="discovery-scheduler")

    async def stop(self):
        try:
            if self.schedule_task:
                self.schedule_task.cancel()
                await asyncio.gather(self.schedule_task, return_exceptions=True)
            if self.active:
                await self.cancel(self.active)
            if self.verification_task:
                self.verification_task.cancel()
                await asyncio.gather(self.verification_task, return_exceptions=True)
        finally:
            if self.lease is not None:
                self.lease.close()
                self.lease = None
            self.jobs.clear()
            self.last_admitted = None
            self.last_verification = None
            self.verification_task = None
            self.schedule_task = None

    async def run_schedule(self):
        schedule = self.settings.discovery_schedule
        if schedule is None:
            return
        scope = self.scope(schedule.scope_id, schedule.actor_id)
        if scope is None or (schedule.mode == "hybrid_icmp" and not scope.allow_icmp):
            audit.error("discovery_schedule_disabled reason=invalid_scope_or_mode")
            return
        try:
            targets = policy.parse_range(schedule.range, scope.ranges, self.settings.discovery_max_hosts)
        except ValueError:
            audit.error("discovery_schedule_disabled reason=invalid_range")
            return
        while self.available:
            await asyncio.sleep(schedule.interval_seconds)
            try:
                if await asyncio.to_thread(active_admin, schedule.actor_id):
                    self.submit(schedule.actor_id, scope, targets, schedule.mode)
                else:
                    audit.warning("discovery_schedule_skipped reason=actor_unavailable scope=%s", scope.id)
            except (DiscoveryBusy, DiscoveryRateLimit, DiscoveryUnavailable):
                audit.info("discovery_schedule_skipped reason=worker_busy scope=%s", scope.id)
            except Exception as exc:
                audit.warning("discovery_schedule_skipped scope=%s error_type=%s", scope.id, type(exc).__name__)

    def prune(self):
        cutoff = monotonic() - self.settings.discovery_result_ttl_seconds
        expired = [job.id for job in self.jobs.values()
                   if job.ended is not None and job.ended < cutoff and not job.verification_active]
        for job_id in expired:
            del self.jobs[job_id]

    def scopes_for(self, actor_id: int) -> list[DiscoveryScopeConfig]:
        return [scope for scope in self.settings.discovery_scopes if not scope.admin_ids or actor_id in scope.admin_ids]

    def scope(self, scope_id: str, actor_id: int) -> DiscoveryScopeConfig | None:
        return next((scope for scope in self.scopes_for(actor_id) if scope.id == scope_id), None)

    def submit(self, actor_id: int, scope: DiscoveryScopeConfig, targets: Targets, mode: DiscoveryMode) -> ScanJob:
        if not self.available:
            raise DiscoveryUnavailable()
        if self.active or self.verification_task:
            raise DiscoveryBusy()
        if self.last_admitted is not None and monotonic() - self.last_admitted < self.settings.discovery_start_interval_seconds:
            raise DiscoveryRateLimit()
        self.prune()
        if len(self.jobs) >= self.MAX_HISTORY:
            del self.jobs[next(iter(self.jobs))]
        job = ScanJob(actor_id, scope, targets, mode, Results(min(2048, 2 * self.settings.discovery_max_hosts)))
        self.last_admitted = monotonic()
        self.active = self.jobs[job.id] = job
        job.task = asyncio.create_task(self.run(job), name="network-discovery")
        audit.info("discovery_started actor=%d job=%s scope=%s mode=%s", actor_id, job.id, scope.id, mode)
        return job

    def get(self, actor_id: int, job_id: UUID) -> ScanJob | None:
        self.prune()
        job = self.jobs.get(job_id)
        return job if job and job.actor_id == actor_id else None

    def recent(self, actor_id: int) -> list[DiscoveryStatus]:
        self.prune()
        scopes = {scope.id for scope in self.scopes_for(actor_id)}
        return [job.status() for job in reversed(self.jobs.values())
                if job.actor_id == actor_id and job.scope.id in scopes]

    def verify(self, job: ScanJob, requested, *, include_streams=False):
        if not self.available:
            raise DiscoveryUnavailable()
        if self.active or self.verification_task or job.ended is None:
            raise DiscoveryBusy()
        if self.last_verification is not None and monotonic() - self.last_verification < self.settings.discovery_start_interval_seconds:
            raise DiscoveryRateLimit()
        self.last_verification = monotonic()
        job.verification_active = True
        for device, _ in requested:
            device.verification_message = "Waiting for verification."
        job.results.revision += 1
        self.verification_task = asyncio.create_task(
            self.run_verification(job, requested, include_streams=include_streams), name="discovery-verification",
        )
        audit.info("discovery_verification_started actor=%d job=%s scope=%s count=%d",
                   job.actor_id, job.id, job.scope.id, len(requested))
        return self.verification_task

    async def run_verification(self, job: ScanJob, requested, *, include_streams=False):
        verified = 0
        streams = []
        remaining = list(requested)
        types = {(item.manufacturer.strip().casefold(), item.model.strip().casefold()): item.device_type
                 for item in self.settings.discovery_device_models}
        try:
            inventory = await asyncio.to_thread(policy.server_interfaces)
            interface = policy.selected_interface(job.scope, inventory)
            if interface is None:
                for device, _ in requested:
                    device.verification_message = "The selected interface is unavailable."
                return streams
            excluded = {item.address for item in inventory} | policy.network_endpoints(interface.network)
            capacity = asyncio.Semaphore(2)
            async with protocols.onvif_client(interface, self.settings.discovery_probe_timeout_seconds,
                                              self.settings.discovery_ca_bundle) as client:
                async def work(device, credentials):
                    nonlocal verified
                    async with capacity:
                        address = IPv4Address(device.ip)
                        if job.targets.contains(address) and policy.safe_target(address, excluded, self.settings.discovery_denied_ranges):
                            profiles = await verification.verify_one(
                                client, device, job.scope, credentials, timeout=9, include_streams=include_streams,
                            )
                            streams.extend(profiles)
                            verified += int(device.authentication == "verified")
                            if device.authentication == "verified" and device.manufacturer and device.model:
                                identity = (device.manufacturer.casefold(), device.model.casefold())
                                device.device_type = types.get(identity, "unknown")
                        else:
                            device.verification_message = "This device is outside the current approved network scope."
                        remaining.remove((device, credentials))
                        job.results.revision += 1

                async with asyncio.timeout(58):
                    async with asyncio.TaskGroup() as group:
                        for device, credentials in requested:
                            group.create_task(work(device, credentials))
            await mark_registered(job.results, identities=[device for device, _ in requested
                                                         if device.authentication == "verified"])
        except Exception as exc:
            audit.warning("discovery_verification_interrupted job=%s error_type=%s", job.id, type(exc).__name__)
        finally:
            for device, _ in remaining:
                if device.verification_message == "Waiting for verification.":
                    device.verification_message = "Verification ended before this device could be checked."
            job.results.revision += 1
            job.verification_active = False
            self.verification_task = None
            audit.info("discovery_verification_ended actor=%d job=%s verified=%d", job.actor_id, job.id, verified)
        return streams

    async def cancel(self, job: ScanJob):
        if job.ended is not None or job.task is None:
            return
        if not job.task.cancelling():
            job.task.cancel()
        await asyncio.shield(asyncio.gather(job.task, return_exceptions=True))
        # Cancelling a task before its coroutine starts skips its finally block.
        if job.ended is None:
            self.finish(job, "cancelled")

    def finish(self, job: ScanJob, state: str):
        job.ended = monotonic()
        job.state = state
        if self.active is job:
            self.active = None
        audit.info("discovery_ended actor=%d job=%s scope=%s state=%s results=%d",
                   job.actor_id, job.id, job.scope.id, state, len(job.results.devices))

    async def run(self, job: ScanJob):
        job.state = "running"
        state = "complete"
        try:
            async with asyncio.timeout(self.settings.discovery_timeout_seconds):
                await scan(job, self.settings)
        except asyncio.CancelledError:
            state = "cancelled"
            raise
        except TimeoutError:
            state = "timed_out"
            job.warnings.append("The scan timed out. Results collected so far are available.")
        except ValueError as exc:
            state = "failed"
            job.warnings.append(str(exc))
        except Exception as exc:
            state = "failed"
            audit.error("discovery_failed job=%s error_type=%s", job.id, type(exc).__name__)
            job.warnings.append("Discovery stopped unexpectedly. Check the server and try a narrower range.")
        finally:
            self.finish(job, state)


discovery_jobs = DiscoveryJobs(settings)
