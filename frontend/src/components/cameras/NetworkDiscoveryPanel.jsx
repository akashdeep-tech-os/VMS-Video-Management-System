import { useCallback, useEffect, useRef, useState } from "react";
import { BiChevronLeft, BiChevronRight } from "react-icons/bi";
import { FiPlus } from "react-icons/fi";
import discoveryService from "../../api/discoveryService";
import DiscoveredDeviceModal from "./DiscoveredDeviceModal";

const PAGE_SIZES = [12, 25, 50, 100];
const FIRST_PAGE = { offset: 0, limit: 50 };
const EMPTY_PAGE = { devices: [], total: 0, offset: 0 };
const INPUT =
  "min-w-0 max-w-full rounded-lg border border-[var(--border-color)] bg-[var(--input-bg)] p-2 text-sm text-[var(--text-dark)]";
const BUTTON =
  "rounded-lg border border-[var(--border-color)] px-3 py-2 text-sm font-semibold hover:bg-[var(--hover-bg)] disabled:cursor-not-allowed disabled:opacity-40";
const PRIMARY = `${BUTTON} bg-[var(--primary-color)] text-white hover:opacity-90 hover:bg-[var(--primary-color)]`;
const HEADER_CELL = "border-r border-[var(--border-color)] px-3 py-2.5 last:border-r-0";
const BODY_CELL = "border-r border-b border-[var(--border-color)] px-3 py-2 last:border-r-0 group-last:border-b-0";
const PAGE_BUTTON = "grid size-8 place-items-center rounded-lg border border-[var(--border-color)] bg-[var(--card-bg)] text-[var(--text-muted)] hover:bg-[var(--hover-bg)] hover:text-[var(--primary-color)] disabled:cursor-not-allowed disabled:opacity-40";
const IPV4_OCTET = "(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])";
const IPV4_PATTERN = `(?:${IPV4_OCTET}\\.){3}${IPV4_OCTET}`;

function formatIpv4(address) {
  return [24, 16, 8, 0].map((shift) => (address >>> shift) & 255).join(".");
}

function rangeFromPreset(cidr = "") {
  if (!cidr) return { start: "", end: "" };

  const [address, prefix = "32"] = cidr.split("/");
  const first = address
    .split(".")
    .reduce((value, octet) => value * 256 + Number(octet), 0);
  const size = 2 ** (32 - Number(prefix));
  const reserved = size > 2 ? 1 : 0;
  return {
    start: formatIpv4(first + reserved),
    end: formatIpv4(first + size - 1 - reserved),
  };
}

function isScanning(job) {
  return job?.state === "running" || job?.state === "queued";
}

async function findActiveJob() {
  const jobs = await discoveryService.recent();
  return jobs.find(isScanning) ?? jobs.find((job) => job.verification_active);
}

function DiscoveryTable({
  page,
  pagination,
  changingPage,
  onPageChange,
  selected,
  onSelect,
  onSelectPage,
  onAdd,
}) {
  const scrollArea = useRef(null);
  const { offset, limit, total } = page;
  const eligible = page.devices.filter((device) => device.endpoint);
  const allSelected =
    eligible.length > 0 && eligible.every((device) => selected.has(device.id));

  useEffect(() => {
    if (scrollArea.current) scrollArea.current.scrollTop = 0;
  }, [offset, limit]);

  return (
    <div className="flex min-h-32 flex-col overflow-hidden rounded-xl border border-[var(--border-color)] bg-[var(--card-bg)] shadow-sm">
      <div
        ref={scrollArea}
        className="custom-scrollbar min-h-0 overflow-auto"
        role="region"
        tabIndex={0}
        aria-label="Discovered devices table"
        aria-busy={changingPage}
      >
        <table className="w-full min-w-max border-separate border-spacing-0 text-left text-sm whitespace-nowrap">
          <thead className="sticky top-0 z-10 bg-[var(--card-bg)] text-xs font-semibold tracking-wide uppercase shadow-[0_1px_0_var(--border-color)]">
            <tr className="h-10 bg-[var(--primary-color)]/16">
              <th scope="col" className={`${HEADER_CELL} w-11 text-center`}>
                <input
                  type="checkbox"
                  className="size-4 align-middle accent-[var(--primary-color)]"
                  aria-label="Select all ONVIF devices on this page"
                  checked={allSelected}
                  disabled={!eligible.length}
                  onChange={() =>
                    onSelectPage(
                      eligible.map(({ id }) => id),
                      !allSelected,
                    )
                  }
                />
              </th>
              <th scope="col" className={`${HEADER_CELL} w-14 text-center`}>SN.</th>
              <th scope="col" className={HEADER_CELL}>IP address</th>
              <th scope="col" className={HEADER_CELL}>MAC address</th>
              <th scope="col" className={`${HEADER_CELL} w-36`}>Status</th>
              <th scope="col" className={`${HEADER_CELL} w-24 text-center`}>Actions</th>
            </tr>
          </thead>
          <tbody>
            {page.devices.map((device, index) => {
              const reachable = device.availability === "reachable";
              return (
                <tr
                  key={device.id}
                  className={`group h-11 transition-colors ${selected.has(device.id) ? "bg-[var(--primary-color)]/10" : "hover:bg-[var(--primary-color)]/[0.07]"}`}
                >
                  <td className={`${BODY_CELL} text-center`}>
                    <input
                      type="checkbox"
                      className="size-4 align-middle accent-[var(--primary-color)]"
                      aria-label={`Select ${device.ip}`}
                      checked={selected.has(device.id)}
                      disabled={!device.endpoint}
                      onChange={() => onSelect(device.id)}
                    />
                  </td>
                  <td className={`${BODY_CELL} text-center tabular-nums text-[var(--text-muted)]`}>
                    {offset + index + 1}
                  </td>
                  <td className={`${BODY_CELL} font-mono text-[var(--primary-color)]`}>
                    {device.ip}
                  </td>
                  <td className={BODY_CELL}>{device.mac || "Not available"}</td>
                  <td className={BODY_CELL}>
                    <span className={`inline-flex items-center gap-2 ${reachable ? "text-[var(--success)]" : "text-[var(--text-muted)]"}`}>
                      <span aria-hidden="true" className="size-2 rounded-full bg-current" />
                      {reachable ? "Reachable" : "Observed"}
                    </span>
                  </td>
                  <td className={`${BODY_CELL} text-center`}>
                    <button
                      type="button"
                      onClick={() => onAdd(device)}
                      className="inline-grid size-8 place-items-center rounded-lg text-[var(--primary-color)] hover:bg-[var(--primary-color)]/10"
                      aria-label={`Add device ${device.ip}`}
                      aria-haspopup="dialog"
                      title="Add device"
                    >
                      <FiPlus size={17} aria-hidden="true" />
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[var(--border-color)] bg-[var(--input-bg)] px-3 py-2.5 text-sm">
        <div className="flex flex-wrap items-center gap-2.5">
          <p className="text-[var(--text-muted)]">
            Showing <strong className="text-[var(--text-dark)]">{offset + 1}–{offset + page.devices.length}</strong> of{" "}
            <strong className="text-[var(--text-dark)]">{total}</strong>
          </p>
          <select
            aria-label="Rows per page"
            value={changingPage ? pagination.limit : limit}
            onChange={(event) => onPageChange({ offset: 0, limit: Number(event.target.value) })}
            className="h-8 cursor-pointer rounded-lg border border-[var(--border-color)] bg-[var(--card-bg)] px-2 text-xs font-semibold"
          >
            {PAGE_SIZES.map((size) => <option key={size} value={size}>{size} rows</option>)}
          </select>
        </div>
        <nav aria-label="Discovery results pages" className="ml-auto flex items-center gap-1">
          <button
            type="button"
            aria-label="Previous page"
            className={PAGE_BUTTON}
            disabled={changingPage || offset === 0}
            onClick={() => onPageChange({ offset: Math.max(0, offset - limit), limit })}
          >
            <BiChevronLeft size={16} aria-hidden="true" />
          </button>
          <span aria-current="page" className="grid h-8 min-w-8 place-items-center rounded-lg bg-[var(--primary-color)] px-1 text-xs font-semibold text-white">
            {Math.floor(offset / limit) + 1}
          </span>
          <button
            type="button"
            aria-label="Next page"
            className={PAGE_BUTTON}
            disabled={changingPage || offset + limit >= total}
            onClick={() => onPageChange({ offset: offset + limit, limit })}
          >
            <BiChevronRight size={16} aria-hidden="true" />
          </button>
        </nav>
      </div>
    </div>
  );
}

export default function NetworkDiscoveryPanel({ active, onAddCamera }) {
  const panel = useRef(null);
  const [inventory, setInventory] = useState(null);
  const [inventoryError, setInventoryError] = useState("");
  const [inventoryAttempt, setInventoryAttempt] = useState(0);
  const [scopeId, setScopeId] = useState("");
  const [rangeDraft, setRangeDraft] = useState(null);
  const [job, setJob] = useState(null);
  const [page, setPage] = useState(EMPTY_PAGE);
  const [pagination, setPagination] = useState(FIRST_PAGE);
  const [selected, setSelected] = useState(new Set());
  const [deviceToAdd, setDeviceToAdd] = useState(null);
  const [verificationOpen, setVerificationOpen] = useState(false);
  const [useOverrides, setUseOverrides] = useState(false);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState("");
  const [pollError, setPollError] = useState("");
  const [pageError, setPageError] = useState("");
  const availableInterfaces =
    inventory?.interfaces.filter(({ available }) => available) ?? [];
  const scope =
    availableInterfaces.find(({ id }) => id === scopeId) ??
    availableInterfaces[0];
  const scanRange =
    rangeDraft && rangeDraft.scopeId === scope?.id
      ? rangeDraft.addresses
      : rangeFromPreset(scope?.approved_ranges[0]);
  const jobId = job?.id;
  const revision = job?.revision;
  const scanning = isScanning(job);
  const polling = scanning || Boolean(job?.verification_active);
  const scanInputsDisabled = !scope?.available || polling || busy;

  const trackJob = useCallback((status) => {
    setPage(EMPTY_PAGE);
    setPagination((prior) => ({ ...prior, offset: 0 }));
    setSelected(new Set());
    setVerificationOpen(false);
    setActionError("");
    setPollError("");
    setPageError("");
    setJob(status);
  }, []);

  useEffect(() => {
    if (active) panel.current?.focus({ preventScroll: true });
  }, [active]);

  useEffect(() => {
    if (!active) return;
    let current = true;
    discoveryService
      .interfaces()
      .then((data) => {
        if (!current) return;
        setInventory(data);
        setInventoryError("");
      })
      .catch((error) => {
        if (!current) return;
        setInventoryError(
          error.status === 403
            ? "An administrator account is required to scan this network."
            : error.message,
        );
      });
    return () => {
      current = false;
    };
  }, [active, inventoryAttempt]);

  useEffect(() => {
    if (!active || !inventory?.enabled || jobId || busy) return;
    let current = true;
    findActiveJob()
      .then((status) => {
        if (current && status) trackJob(status);
      })
      .catch(() => {});
    return () => {
      current = false;
    };
  }, [active, inventory?.enabled, jobId, busy, trackJob]);

  useEffect(() => {
    if (!active || !jobId || !polling || busy) return;
    let current = true;
    let timer;
    const poll = async () => {
      let interval = 1500;
      try {
        const status = await discoveryService.status(jobId);
        if (!current) return;
        setJob(status);
        setPollError("");
        if (!isScanning(status) && !status.verification_active) return;
      } catch (error) {
        if (!current) return;
        setPollError(error.message);
        if ([401, 403, 404, 410].includes(error.status)) {
          setJob(null);
          return;
        }
        interval = 4000;
      }
      timer = setTimeout(poll, interval);
    };
    timer = setTimeout(poll, 750);
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [active, jobId, polling, busy]);

  useEffect(() => {
    if (!active || !jobId) return;
    let current = true;
    const timer = setTimeout(() => {
      discoveryService
        .results(jobId, pagination)
        .then((next) => {
          if (current) {
            setPage({ ...next, limit: pagination.limit });
            setPageError("");
          }
        })
        .catch((error) => {
          if (current) setPageError(error.message);
        });
    }, 200);
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [active, jobId, revision, pagination]);

  const changeScope = (id) => {
    setScopeId(id);
    setRangeDraft(null);
  };

  const updateRange = (addresses) => {
    setRangeDraft((prior) => ({
      scopeId: scope.id,
      addresses: {
        ...(prior?.scopeId === scope.id ? prior.addresses : scanRange),
        ...addresses,
      },
    }));
  };

  const start = async (event) => {
    event.preventDefault();
    if (scanInputsDisabled) return;
    const mode = scope.modes.includes("hybrid")
      ? "hybrid"
      : (scope.modes[0] ?? "hybrid");
    setBusy(true);
    setActionError("");
    try {
      const status = await discoveryService.start({
        scope_id: scope.id,
        range: `${scanRange.start.trim()}-${scanRange.end.trim()}`,
        mode,
      });
      trackJob(status);
    } catch (error) {
      if (error.status === 409) {
        const runningJob = await findActiveJob().catch(() => null);
        if (runningJob) {
          trackJob(runningJob);
          return;
        }
      }
      setActionError(error.message);
    } finally {
      setBusy(false);
    }
  };

  const stop = async () => {
    setBusy(true);
    setActionError("");
    try {
      setJob(await discoveryService.cancel(jobId));
    } catch (error) {
      setActionError(error.message);
    } finally {
      setBusy(false);
    }
  };

  const selectDevices = (ids, checked) =>
    setSelected((prior) => {
      const next = new Set(prior);
      ids.forEach((id) => {
        if (checked) next.add(id);
        else next.delete(id);
      });
      return next;
    });

  const verify = async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const fields = new FormData(form);
    const credentials = {
      username: fields.get("username"),
      password: fields.get("password"),
    };
    const devices = [...selected].map((id) => {
      const username = fields.get(`username-${id}`);
      const password = fields.get(`password-${id}`);
      return username && password
        ? { id, credentials: { username, password } }
        : { id };
    });
    form.reset();
    setBusy(true);
    setActionError("");
    try {
      setJob(
        await discoveryService.verify({
          job_id: jobId,
          credentials:
            credentials.username && credentials.password
              ? credentials
              : undefined,
          devices,
        }),
      );
      setVerificationOpen(false);
    } catch (error) {
      setActionError(error.message);
    } finally {
      setBusy(false);
    }
  };

  if (!active) {
    if (deviceToAdd) setDeviceToAdd(null);
    if (verificationOpen || useOverrides) {
      setVerificationOpen(false);
      setUseOverrides(false);
    }
    return null;
  }

  return (
    <section
      ref={panel}
      aria-label="Network Discovery"
      tabIndex={-1}
      className="@container/discovery flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden   bg-[var(--card-bg)] text-[var(--text-dark)] shadow-sm"
    >
      <div className="custom-scrollbar flex min-h-0 flex-1 flex-col gap-4 overflow-x-hidden overflow-y-auto">
        {inventoryError && (
          <div
            role="alert"
            className="flex shrink-0 flex-wrap items-center gap-3 text-sm"
          >
            <span>{inventoryError}</span>
            <button
              type="button"
              className={BUTTON}
              onClick={() => setInventoryAttempt((attempt) => attempt + 1)}
            >
              Retry
            </button>
          </div>
        )}
        {!inventory && !inventoryError && (
          <p role="status" className="shrink-0 text-sm">
            Loading approved network interfaces…
          </p>
        )}
        {inventory?.enabled === false && (
          <p role="status" className="shrink-0 text-sm">
            Discovery is disabled on this server or the discovery worker is
            unavailable.
          </p>
        )}
        {inventory?.enabled && (
          <form
            onSubmit={start}
            className="shrink-0 space-y-3 rounded-lg border border-[var(--border-color)] p-3"
          >
            {availableInterfaces.length > 1 && (
              <label className="grid min-w-0 gap-1 text-sm @sm/discovery:max-w-sm">
                Network interface
                <select
                  className={INPUT}
                  name="networkInterface"
                  value={scope?.id}
                  onChange={(event) => changeScope(event.target.value)}
                  disabled={polling || busy}
                >
                  {availableInterfaces.map((entry) => (
                    <option key={entry.id} value={entry.id}>
                      {entry.name} · {entry.interface} · {entry.address}
                    </option>
                  ))}
                </select>
              </label>
            )}
            <div className="grid items-end gap-3 @3xl/discovery:grid-cols-[minmax(0,1fr)_max-content]">
              <div className="grid min-w-0 gap-3 @sm/discovery:grid-cols-2">
                {[
                  {
                    field: "start",
                    label: "Start IP Address",
                    example: "192.168.1.1",
                  },
                  {
                    field: "end",
                    label: "End IP Address",
                    example: "192.168.1.254",
                  },
                ].map(({ field, label, example }) => (
                  <label key={field} className="grid min-w-0 gap-1 text-sm">
                    {label}
                    <input
                      className={`${INPUT} font-mono`}
                      name={`${field}Ip`}
                      inputMode="decimal"
                      autoComplete="off"
                      spellCheck={false}
                      pattern={IPV4_PATTERN}
                      title="Enter an IPv4 address, for example 192.168.1.1"
                      maxLength={15}
                      placeholder={example}
                      value={scanRange[field]}
                      disabled={scanInputsDisabled}
                      onChange={(event) =>
                        updateRange({ [field]: event.target.value })
                      }
                      required
                    />
                  </label>
                ))}
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2 @3xl/discovery:flex-nowrap">
                <div className="flex shrink-0 gap-2 whitespace-nowrap">
                  <button
                    className={PRIMARY}
                    type="submit"
                    disabled={scanInputsDisabled}
                  >
                    {scanning ? "Scanning…" : job ? "Rescan" : "Start Scan"}
                  </button>
                  <button
                    className={BUTTON}
                    type="button"
                    onClick={stop}
                    disabled={!scanning || busy}
                  >
                    Stop Scan
                  </button>
                </div>
                <output
                  aria-label="Total discovered"
                  className="ml-auto flex shrink-0 items-center gap-2 text-right text-xs whitespace-nowrap text-[var(--text-muted)] @sm/discovery:text-sm"
                >
                  Total discovered
                  <strong className="text-base tabular-nums text-[var(--text-dark)]">
                    {job?.summary.total ?? 0}
                  </strong>
                </output>
              </div>
            </div>
            {!scope && (
              <p className="text-sm" role="status">
                No approved interface is available.
              </p>
            )}
          </form>
        )}
        {[actionError, pollError, pageError]
          .filter(Boolean)
          .map((message, index) => (
            <p role="alert" className="shrink-0 text-sm text-red-500" key={index}>
              {message}
            </p>
          ))}
        {job && (
          <>
            {job.warnings.map((warning) => (
              <p className="shrink-0 text-sm text-[var(--text-muted)]" key={warning}>
                {warning}
              </p>
            ))}
            {page.devices.length > 0 ? (
              <DiscoveryTable
                page={page}
                pagination={pagination}
                changingPage={!pageError && (page.offset !== pagination.offset || page.limit !== pagination.limit)}
                onPageChange={(next) => {
                  setPageError("");
                  setPagination(next);
                }}
                selected={selected}
                onSelectPage={selectDevices}
                onSelect={(id) => selectDevices([id], !selected.has(id))}
                onAdd={(device) => setDeviceToAdd({ device, jobId })}
              />
            ) : (
              !pageError && (
                <p
                  role="status"
                  className="shrink-0 py-4 text-sm text-[var(--text-muted)]"
                >
                  {scanning
                    ? "Waiting for discovery results…"
                    : job.summary.total
                      ? "Loading discovered devices…"
                      : "No devices were discovered."}
                </p>
              )
            )}
            {selected.size > 0 && (
              <div className="flex shrink-0 flex-wrap items-center gap-2 text-sm">
                <span>{selected.size} selected</span>
                <button
                  type="button"
                  className={PRIMARY}
                  disabled={selected.size > 12 || polling || busy}
                  onClick={() => setVerificationOpen((open) => !open)}
                >
                  Verify Selected
                </button>
                <button
                  type="button"
                  className={BUTTON}
                  onClick={() => {
                    setSelected(new Set());
                    setVerificationOpen(false);
                  }}
                >
                  Clear selection
                </button>
                {selected.size > 12 && (
                  <span>Select up to 12 devices per verification request.</span>
                )}
              </div>
            )}
            {verificationOpen && selected.size > 0 && (
              <form
                onSubmit={verify}
                className="shrink-0 space-y-3 rounded-lg border border-[var(--border-color)] p-3"
              >
                <div className="grid gap-3 @sm/discovery:grid-cols-2">
                  <label className="grid gap-1 text-sm">
                    Common username
                    <input
                      className={INPUT}
                      name="username"
                      maxLength={255}
                      autoComplete="off"
                      required={!useOverrides}
                    />
                  </label>
                  <label className="grid gap-1 text-sm">
                    Common password
                    <input
                      className={INPUT}
                      name="password"
                      type="password"
                      maxLength={255}
                      autoComplete="new-password"
                      required={!useOverrides}
                    />
                  </label>
                </div>
                <label className="flex items-center gap-2 text-sm">
                  <input
                    type="checkbox"
                    checked={useOverrides}
                    onChange={(event) => setUseOverrides(event.target.checked)}
                  />
                  Use device-specific credentials
                </label>
                {useOverrides &&
                  [...selected].map((id) => (
                    <div
                      key={id}
                      className="grid items-center gap-2 @lg/discovery:grid-cols-3"
                    >
                      <span className="text-xs break-all">
                        {page.devices.find((device) => device.id === id)?.ip ||
                          id}
                      </span>
                      <input
                        className={INPUT}
                        name={`username-${id}`}
                        aria-label={`Username for device ${id}`}
                        placeholder="Username"
                        maxLength={255}
                        autoComplete="off"
                      />
                      <input
                        className={INPUT}
                        name={`password-${id}`}
                        aria-label={`Password for device ${id}`}
                        placeholder="Password"
                        type="password"
                        maxLength={255}
                        autoComplete="new-password"
                      />
                    </div>
                  ))}
                <button
                  type="submit"
                  className={PRIMARY}
                  disabled={polling || busy || selected.size > 12}
                >
                  Verify credentials
                </button>
              </form>
            )}
          </>
        )}
      </div>
      {deviceToAdd && (
        <DiscoveredDeviceModal
          device={deviceToAdd.device}
          jobId={deviceToAdd.jobId}
          scanBusy={polling || busy}
          onClose={() => setDeviceToAdd(null)}
          onSave={onAddCamera}
        />
      )}
    </section>
  );
}
