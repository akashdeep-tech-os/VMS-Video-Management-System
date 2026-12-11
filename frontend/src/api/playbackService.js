// Client for the playback endpoints of the FastAPI backend (/api/v1/playback).
//
// The backend returns RAW JSON (no {data} envelope), so this module fetches
// directly instead of going through apiClient.js - it still reuses the JWT
// that apiClient stores.
import { getToken } from "./apiClient";

// Same base URL resolution as apiClient.js. The playback calls used to fall
// back straight to "http://localhost:8000/api/v1", which broke every playback
// request in Docker/production: the frontend is served by nginx with
// VITE_API_BASE_URL=/api/v1, so start/seek/stop/download went to the viewer's
// own machine (nothing listening on 8000) and the NVR was never asked for the
// recording. Resolve in order: explicit playback override -> the API base the
// rest of the app uses -> local dev default.
const PLAYBACK_BASE =
  import.meta.env.VITE_PLAYBACK_API_BASE_URL ||
  import.meta.env.VITE_API_BASE_URL ||
  "http://localhost:8000/api/v1";

const HLS_BASE =
  import.meta.env.VITE_MEDIAMTX_HLS_BASE_URL || "http://localhost:8888";

const WEBRTC_BASE =
  import.meta.env.VITE_MEDIAMTX_WEBRTC_BASE_URL || "http://localhost:8889";

function authHeaders(hasBody) {
  const headers = {};
  if (hasBody) headers["Content-Type"] = "application/json";
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  return headers;
}

/** POST helper that returns the parsed JSON body (or throws with .status). */
async function post(path, body) {
  const res = await fetch(`${PLAYBACK_BASE}${path}`, {
    method: "POST",
    headers: authHeaders(true),
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const message = await extractError(res);
    const err = new Error(message);
    err.status = res.status;
    throw err;
  }
  return res.json();
}

async function extractError(res) {
  try {
    const data = await res.json();
    return (
      data?.message || data?.detail || data?.error?.message ||
      `Request failed (${res.status})`
    );
  } catch {
    return `Request failed (${res.status})`;
  }
}

const playbackService = {
  /**
   * Start recorded playback. Registers the NVR's RTSP playback window
   * (starttime/endtime) as a MediaMTX path and returns
   * { cameraId, date, startTime, endTime, mediaMtxPath, webrtcUrl, status }.
   */
  start({ cameraId, date, time, endTime }) {
    return post("/playback/start", { cameraId, date, time, endTime });
  },

  /** Seek: re-register the same camera/date from a new time. Same response shape. */
  seek({ cameraId, date, time, endTime }) {
    return post("/playback/seek", { cameraId, date, time, endTime });
  },

  /** Stop/de-register a MediaMTX playback path (frees the NVR session). */
  async stop(mediaMtxPath) {
    if (!mediaMtxPath) return;
    try {
      await fetch(
        `${PLAYBACK_BASE}/playback/stop?mediaMtxPath=${encodeURIComponent(mediaMtxPath)}`,
        { method: "DELETE", headers: authHeaders(false) }
      );
    } catch (err) {
      // Best-effort cleanup - never surface to the user.
      console.warn("playback stop failed:", err);
    }
  },

  /**
   * Download a recorded window as MP4. A plain <a href> can't send the Bearer
   * header, so we fetch to a Blob and save via a temporary object URL.
   */
  async download(cameraId, { date, startTime, endTime }) {
    const qs = new URLSearchParams({ date, startTime, endTime }).toString();
    const res = await fetch(
      `${PLAYBACK_BASE}/playback/download/${cameraId}?${qs}`,
      { headers: authHeaders(false) }
    );
    if (!res.ok) {
      const message = await extractError(res);
      const err = new Error(message);
      err.status = res.status;
      throw err;
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `camera-${cameraId}_${date}_${startTime}-${endTime}.mp4`.replace(/:/g, "");
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  },

  /**
   * Browser-playable HLS URL for a MediaMTX path. The path already contains the
   * literal slashes MediaMTX expects (playback/cam42/date/time), so it must NOT
   * be URL-encoded.
   */
  hlsUrlFromPath(mediaMtxPath) {
    if (!mediaMtxPath) return null;
    return `${HLS_BASE}/${mediaMtxPath}/index.m3u8`;
  },

  /**
   * Player URL for a playback response. Prefer the URL the backend hands back
   * (it is built from MEDIAMTX_WEBRTC_URL, the same value live view uses, so a
   * remote browser gets the server's address instead of its own localhost);
   * fall back to composing it from the local env when the backend omits it.
   */
  streamUrlFromResponse(resp, mediaMtxPath) {
    if (resp?.webrtcUrl) return resp.webrtcUrl;
    return playbackService.webrtcUrlFromPath(mediaMtxPath);
  },

  /**
   * MediaMTX's built-in WebRTC player page for a path (note: NO "/whep" suffix -
   * that bare endpoint is the raw WHEP signalling API; this URL is the ready-made
   * player page MediaMTX serves, which we embed in an <iframe>). Preferred over
   * HLS: MediaMTX's low-latency HLS muxer is unreliable for the fleet's H265
   * sources, and its own player correctly negotiates WHEP + HEVC where a
   * hand-rolled client is brittle. The path already contains the literal slashes
   * MediaMTX expects, so it must NOT be URL-encoded.
   */
  webrtcUrlFromPath(mediaMtxPath) {
    if (!mediaMtxPath) return null;
    return `${WEBRTC_BASE}/${mediaMtxPath}`;
  },
};

export default playbackService;
