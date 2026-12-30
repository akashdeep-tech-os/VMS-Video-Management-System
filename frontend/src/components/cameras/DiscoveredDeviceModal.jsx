import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { FiX } from "react-icons/fi";
import cameraService from "../../api/cameraService";
import discoveryService from "../../api/discoveryService";

const FIELD = "grid min-w-0 gap-1.5 text-sm font-medium";
const INPUT = "w-full min-w-0 rounded-lg border border-[var(--border-color)] bg-[var(--input-bg)] px-3 py-2.5 text-sm text-[var(--text-dark)] focus:outline-2 focus:outline-[var(--primary-color)]";
const BUTTON = "rounded-lg border border-[var(--border-color)] px-3 py-2 text-sm font-semibold hover:bg-[var(--hover-bg)] disabled:cursor-not-allowed disabled:opacity-50";

function streamPath(value) {
  const path = value.trim();
  if (!path || /[\s#\\]/.test(path) || path.startsWith("//") || path.includes("://")) return "";
  return path.startsWith("/") ? path : `/${path}`;
}

export default function DiscoveredDeviceModal({ device, jobId, scanBusy, onClose, onSave }) {
  const dialog = useRef(null);
  const titleId = useId();
  const recorder = device.device_type === "nvr" || device.device_type === "dvr";
  const [form, setForm] = useState(() => ({
    name: `${recorder ? "NVR" : "Camera"}_${device.ip.replaceAll(".", "_")}`,
    port: device.rtsp_port ?? 554,
    username: "",
    password: "",
    path: "",
    subPath: "",
  }));
  const [profiles, setProfiles] = useState([]);
  const [profileIndex, setProfileIndex] = useState("");
  const [detecting, setDetecting] = useState(false);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const working = detecting || saving;

  useEffect(() => {
    const element = dialog.current;
    element.showModal();
    return () => element.close();
  }, []);

  const update = (event) => {
    const { name, value } = event.currentTarget;
    setForm((prior) => ({ ...prior, [name]: value }));
    setError("");
    if (name === "path" || name === "port") setProfileIndex("");
  };

  const applyProfile = (profile, index) => {
    setProfileIndex(String(index));
    setForm((prior) => ({ ...prior, port: profile.rtsp_port, path: profile.rtsp_path }));
    setError("");
  };

  const detect = async () => {
    setError("");
    setMessage("");
    if (!form.username.trim() || !form.password) {
      setError("Enter the device's ONVIF username and password to auto-detect a stream.");
      return;
    }

    setDetecting(true);
    try {
      const result = await discoveryService.detectStreams({
        job_id: jobId,
        devices: [{ id: device.id }],
        credentials: { username: form.username.trim(), password: form.password },
      });
      if (!dialog.current?.open) return;
      setProfiles(result.profiles);
      if (result.profiles.length === 0) {
        setProfileIndex("");
        setError(`${result.message ?? "No RTSP stream was detected."} Enter a known channel path to continue.`);
        return;
      }
      applyProfile(result.profiles[0], 0);
      setMessage(result.profiles.length === 1 ? "RTSP stream detected." : "Choose a detected stream to add.");
    } catch (err) {
      if (dialog.current?.open) setError(err.message || "Could not detect an RTSP stream.");
    } finally {
      if (dialog.current?.open) setDetecting(false);
    }
  };

  const submit = async (event) => {
    event.preventDefault();
    if (working) return;
    const name = form.name.trim();
    const path = streamPath(form.path);
    const subPath = streamPath(form.subPath);
    if (!name || !path || (form.subPath.trim() && !subPath)) {
      setError("Enter a device name and valid RTSP paths.");
      return;
    }

    setSaving(true);
    setError("");
    try {
      const username = form.username.trim();
      const auth = username || form.password
        ? `${encodeURIComponent(username)}:${encodeURIComponent(form.password)}@`
        : "";
      const base = `rtsp://${auth}${device.ip}:${Number(form.port)}`;
      const camera = await cameraService.createRtsp({
        name,
        rtsp_url: base + path,
        ...(subPath ? { rtsp_sub_url: base + subPath } : {}),
      });
      onSave(camera);
      onClose();
    } catch (err) {
      if (err.status === 409) setError("A stream is already registered at this device IP and RTSP port.");
      else if (err.status === 422) setError("Check the name, RTSP path length, port, and credentials.");
      else setError("Could not add this device. Please try again.");
    } finally {
      setSaving(false);
    }
  };

  return createPortal(
    <dialog
      ref={dialog}
      aria-labelledby={titleId}
      onCancel={(event) => { event.preventDefault(); if (!saving) onClose(); }}
      className="m-auto max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] max-w-lg overflow-auto rounded-2xl border border-[var(--border-color)] bg-[var(--card-bg)] text-[var(--text-dark)] shadow-xl backdrop:bg-black/55"
    >
      <form onSubmit={submit}>
        <div className="flex items-center justify-between gap-3 border-b border-[var(--border-color)] px-4 py-3 sm:px-5">
          <h2 id={titleId} className="text-base font-semibold">Add discovered device</h2>
          <button type="button" aria-label="Close add device" className={BUTTON} disabled={saving} onClick={onClose}>
            <FiX aria-hidden="true" size={17} />
          </button>
        </div>
        <div className="space-y-4 px-4 py-4 sm:px-5">
          <fieldset disabled={working} className="space-y-4">
            <label className={FIELD}>
              {recorder ? "Recorder name" : "Camera name"}
              <input className={INPUT} name="name" value={form.name} onChange={update} required maxLength={120} />
            </label>
            <div className="grid grid-cols-[minmax(0,2fr)_minmax(0,1fr)] gap-3">
              <label className={FIELD}>
                IP address
                <input className={`${INPUT} font-mono text-[var(--primary-color)]`} name="ip" value={device.ip} readOnly />
              </label>
              <label className={FIELD}>
                RTSP port
                <input className={INPUT} name="port" type="number" min={1} max={65535} value={form.port} onChange={update} required />
              </label>
            </div>
            <div className="grid gap-3 sm:grid-cols-2">
              <label className={FIELD}>
                Username
                <input className={INPUT} name="username" value={form.username} onChange={update} autoComplete="off" maxLength={255} />
              </label>
              <label className={FIELD}>
                Password
                <input className={INPUT} name="password" value={form.password} onChange={update} type="password" autoComplete="new-password" maxLength={255} />
              </label>
            </div>
            {profiles.length > 1 && (
              <label className={FIELD}>
                Detected stream
                <select className={INPUT} value={profileIndex} onChange={(event) => applyProfile(profiles[Number(event.target.value)], event.target.value)}>
                  <option value="" disabled>Choose a stream</option>
                  {profiles.map((profile, index) => (
                    <option key={`${profile.rtsp_path}-${index}`} value={index}>{profile.name} · {profile.rtsp_path}</option>
                  ))}
                </select>
              </label>
            )}
            <div className="grid gap-1.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <label htmlFor={`${titleId}-path`} className="text-sm font-medium">Channel path</label>
                {device.endpoint && (
                  <button
                    type="button"
                    className={`${BUTTON} border-[var(--primary-color)]/30 bg-[var(--primary-color)]/10 text-[var(--primary-color)]`}
                    disabled={scanBusy || working}
                    onClick={detect}
                  >
                    {detecting ? "Detecting…" : "Auto-detect"}
                  </button>
                )}
              </div>
              <input id={`${titleId}-path`} className={`${INPUT} font-mono`} name="path" value={form.path} onChange={update} placeholder="/live/ch0" required maxLength={255} />
              {scanBusy && device.endpoint && <p className="text-xs text-[var(--text-muted)]">Auto-detect is available when discovery finishes.</p>}
            </div>
            <label className={FIELD}>
              Substream path (optional)
              <input className={`${INPUT} font-mono`} name="subPath" value={form.subPath} onChange={update} maxLength={255} />
            </label>
          </fieldset>
          {message && <p role="status" className="text-sm text-[var(--text-muted)]">{message}</p>}
          {error && <p role="alert" className="text-sm text-[var(--danger)]">{error}</p>}
        </div>
        <div className="flex justify-end gap-2 border-t border-[var(--border-color)] px-4 py-3 sm:px-5">
          <button type="button" className={BUTTON} disabled={saving} onClick={onClose}>Cancel</button>
          <button type="submit" className="rounded-lg bg-[var(--primary-color)] px-4 py-2 text-sm font-semibold text-white hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-50" disabled={working}>
            {saving ? "Adding…" : "Add Device"}
          </button>
        </div>
      </form>
    </dialog>,
    document.body,
  );
}
