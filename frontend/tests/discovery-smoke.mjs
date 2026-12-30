import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join, resolve, sep } from "node:path";

const [buildPath, chromium] = process.argv.slice(2);
assert(buildPath && chromium, "Pass the production build directory and a Chromium browser executable.");
const root = resolve(buildPath);
const profile = await mkdtemp(join(tmpdir(), "evms-discovery-smoke-"));

async function smoke() {
  const text = (value) => document.body.innerText.includes(value);
  const button = (label) => [...document.querySelectorAll("button")].find((item) => item.textContent.trim() === label);
  const click = (label) => button(label)?.click();
  const deviceRow = () => [...document.querySelectorAll("tr")].find((row) => row.textContent.includes("Registered fixture camera"));
  const discoveryPanel = () => document.querySelector('section[aria-label="Network Discovery"]');
  const editInput = (input, value) => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  };
  const wait = async (predicate, failure) => {
    for (let attempt = 0; attempt < 100; attempt += 1) {
      if (predicate()) return;
      await new Promise((next) => setTimeout(next, 25));
    }
    throw new Error(failure);
  };

  localStorage.setItem("vms_token", "header.eyJyb2xlIjoiQURNSU4iLCJ1aWQiOjh9.signature");
  localStorage.setItem("vms_user", JSON.stringify({ id: 8, username: "fixture-admin", role: "ADMIN" }));
  let scans = 0;
  let inventoryLoads = 0;
  let cancelledJobs = 0;
  let busyResponses = 0;
  const resumeOnOpen = new URLSearchParams(location.search).get("layout") === "resume";
  const busyMessage = "A discovery scan is already running on this server.";
  const submittedScans = [];
  const streamLookups = [];
  const addedStreams = [];
  const fixtureCredentials = { username: "fixture+operator", password: "fixture@pass:#%" };
  const response = (body, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { "Content-Type": "application/json" },
  });
  const status = (id, state, total) => ({
    id, state, stage: "Targeted service discovery", verification_active: false, elapsed_seconds: 1,
    completed: total, total: 1, revision: total, warnings: [],
    summary: { total, cameras: 0, recorders: 0, registered: 0, new: 0, unverified: total },
  });
  const discoveredDevices = Array.from({ length: 14 }, (_, index) => ({
    id: `camera-fixture-${index}`,
    ip: `10.42.6.${20 + index}`,
    device_type: index === 1 ? "nvr" : "unknown",
    endpoint: index < 2 ? `http://10.42.6.${20 + index}:80/onvif/device_service` : null,
    rtsp_port: index === 1 ? 8554 : null,
    availability: index < 2 ? "reachable" : "observed",
    profiles: [],
  }));
  let runningJob = resumeOnOpen ? status("existing", "running", 0) : null;
  window.fetch = async (input, options) => {
    const url = new URL(typeof input === "string" ? input : input.url, location.href);
    const path = url.pathname;
    if (path.endsWith("/cameras")) {
      return response([{ id: 42, name: "Registered fixture camera", ip_address: "10.42.6.15", healthy: true }]);
    }
    if (path.endsWith("/cameras/rtsp") && options?.method === "POST") {
      const payload = JSON.parse(options.body);
      addedStreams.push(payload);
      return response({ id: 43, name: payload.name, ip_address: "10.42.6.21", healthy: true }, 201);
    }
    if (path.endsWith("/discovery/devices/stream-profiles") && options?.method === "POST") {
      const payload = JSON.parse(options.body);
      streamLookups.push(payload);
      const profiles = [{ name: "Main", rtsp_port: 554, rtsp_path: "/live/ch0" }];
      if (payload.devices[0].id === "camera-fixture-1") {
        profiles.push({ name: "Channel 2", rtsp_port: 8554, rtsp_path: "/cam/realmonitor?channel=2&subtype=0" });
      }
      return response({ profiles, message: "Device information verified." });
    }
    if (path.endsWith("/discovery/interfaces")) {
      await new Promise((next) => setTimeout(next, 200));
      const interfaces = [{
        id: "lab", name: "Authorized fixture scope", interface: "eth0", address: "10.42.6.10",
        detected_range: "10.42.6.0/24", approved_ranges: ["10.42.6.0/24"], available: true, modes: ["onvif", "hybrid"],
      }];
      inventoryLoads += 1;
      if (inventoryLoads > 1) interfaces.push({
        id: "wifi", name: "Second fixture scope", interface: "wifi", address: "10.42.8.10",
        detected_range: "10.42.8.0/24", approved_ranges: ["10.42.8.40/31"], available: true, modes: ["onvif"],
      });
      return response({ enabled: true, max_hosts: 256, interfaces });
    }
    if (path.endsWith("/discovery/jobs")) {
      if (options?.method !== "POST") return response(runningJob ? [runningJob] : []);
      if (runningJob) {
        busyResponses += 1;
        return response({ detail: busyMessage }, 409);
      }
      submittedScans.push(JSON.parse(options.body));
      scans += 1;
      if (scans === 1) return response({ detail: "Fixture scan rejected" }, 422);
      return response(status(scans === 2 ? "empty" : "found", "queued", 0), 202);
    }
    if (path.endsWith("/results")) {
      const devices = path.endsWith("/jobs/found/results") ? discoveredDevices : [];
      const offset = Number(url.searchParams.get("offset"));
      const limit = Number(url.searchParams.get("limit"));
      return response({ devices: devices.slice(offset, offset + limit), total: devices.length, revision: devices.length, offset });
    }
    if (path.endsWith("/jobs/empty")) return response(status("empty", "complete", 0));
    if (path.endsWith("/jobs/found")) return response(status("found", "complete", discoveredDevices.length));
    if (path.endsWith("/jobs/existing")) return response(runningJob ?? status("existing", "cancelled", 0));
    if (path.endsWith("/jobs/existing/cancel") && options?.method === "POST") {
      cancelledJobs += 1;
      runningJob = null;
      return response(status("existing", "cancelled", 0));
    }
    return response([]);
  };

  const stopRecoveredScan = async () => {
    await wait(() => button("Scanning…") && !button("Stop Scan").disabled, "Running scan was not restored with Stop Scan enabled");
    if (text(busyMessage)) throw new Error("The busy error was still shown for the restored scan");
    click("Stop Scan");
    await wait(() => cancelledJobs === 1 && button("Rescan") && !button("Rescan").disabled && button("Stop Scan").disabled,
      "Stop Scan did not cancel the restored job and return the scan controls to idle");
  };

  try {
    await wait(() => button("Add Device") && button("Auto Network Discovery"), "Device actions missing");
    click("Add Device");
    await wait(() => document.querySelector('input[name="name"]'), "Manual Add Device did not open");
    const manualHeading = [...document.querySelectorAll("h2")].find((item) => item.textContent.trim() === "Add Device");
    manualHeading.parentElement.parentElement.querySelector("button").click();
    await wait(() => !document.querySelector('input[name="name"]'), "Manual Add Device did not close");

    await wait(() => deviceRow(), "Registered device table is missing");
    const deviceContainer = deviceRow().closest("table").parentElement.parentElement;
    const deviceHeader = deviceContainer.parentElement.previousElementSibling;
    const layout = document.querySelector(".main-layout");
    deviceRow().querySelector('input[type="checkbox"]').click();
    click("Auto Network Discovery");
    await wait(() => discoveryPanel() && text("Loading approved network interfaces"), "Inline discovery loading state missing");
    const panel = discoveryPanel();
    if (panel.parentElement !== deviceContainer || deviceRow() || panel.closest('dialog, [role="dialog"]')) {
      throw new Error("Discovery must replace the device table in its existing container");
    }
    const backButton = button("Back to Device Management");
    if (!backButton || !deviceHeader.contains(backButton)) {
      throw new Error("The Device Management header must contain the Back button");
    }
    await wait(() => document.activeElement === panel, "Discovery panel did not receive focus");
    if (resumeOnOpen) {
      await stopRecoveredScan();
      if (scans || busyResponses) throw new Error("Opening discovery sent an unexpected new scan request");
      document.body.dataset.discoverySmoke = "passed";
      return;
    }
    await wait(() => button("Start Scan") && !button("Start Scan").disabled, "Start Scan did not enable");
    const discoveredTotal = panel.querySelector('output[aria-label="Total discovered"]');
    if (!discoveredTotal || discoveredTotal.querySelector("strong")?.textContent !== "0") {
      throw new Error("The scan controls did not show an initial total of zero");
    }
    const startScanBounds = button("Start Scan").getBoundingClientRect();
    const stopBounds = button("Stop Scan").getBoundingClientRect();
    const totalBounds = discoveredTotal.getBoundingClientRect();
    if (startScanBounds.right > stopBounds.left || Math.abs(startScanBounds.top - stopBounds.top) > 1) {
      throw new Error("The Start Scan and Stop Scan buttons are not on the same row");
    }
    if (totalBounds.left < stopBounds.right || totalBounds.top >= stopBounds.bottom) {
      throw new Error("The discovered total is not on the right of the scan buttons");
    }
    if (panel.querySelector("form details, form select")) {
      throw new Error("Optional setup controls are exposed in the default scan form");
    }
    const startIp = () => panel.querySelector('input[name="startIp"]');
    const endIp = () => panel.querySelector('input[name="endIp"]');
    await wait(() => startIp()?.value === "10.42.6.1" && endIp()?.value === "10.42.6.254", "Default range did not fill in usable addresses");
    if (matchMedia("(min-width: 1024px)").matches) {
      const endBounds = endIp().getBoundingClientRect();
      if (startScanBounds.left < endBounds.right || Math.abs(startScanBounds.bottom - endBounds.bottom) > 1) {
        throw new Error("The scan buttons are not beside the IP fields on desktop");
      }
    }
    editInput(startIp(), "10.42.6.20");
    editInput(endIp(), "10.42.6.30");
    click("Start Scan");
    await wait(() => text("Fixture scan rejected"), "Scan error state missing");
    const firstScan = submittedScans[0];
    if (firstScan.range !== "10.42.6.20-10.42.6.30" || firstScan.scope_id !== "lab" || firstScan.mode !== "hybrid") {
      throw new Error("Scan did not use the edited range and automatic scan settings");
    }

    click("Start Scan");
    await wait(() => text("No devices were discovered"), "Empty terminal results missing");
    click("Rescan");
    const addDevice = (ip) => panel.querySelector(`[aria-label="Add device ${ip}"]`);
    await wait(() => addDevice("10.42.6.20"), "Discovered row did not render");
    await wait(() => discoveredTotal.querySelector("strong").textContent === "14", "The discovered total did not update");
    if (panel.querySelector('dl, progress, [aria-label="Search discovered devices"], [aria-label="Filter device type"], [aria-label="Filter registration status"]')) {
      throw new Error("The redundant discovery statistics or filters are still rendered");
    }
    const table = panel.querySelector('[aria-label="Discovered devices table"]');
    const headers = [...table.querySelectorAll("thead th")].map((header) => header.textContent.trim());
    if (headers.join("|") !== "|SN.|IP address|MAC address|Status|Actions" ||
      table.querySelector("tbody tr")?.cells.length !== headers.length) {
      throw new Error("Discovered devices table has unexpected columns");
    }
    const tableCard = table.parentElement;
    const rowsPerPage = tableCard.querySelector('[aria-label="Rows per page"]');
    if (rowsPerPage?.value !== "50" || !tableCard.textContent.includes("Showing 1–14 of 14") ||
      !table.textContent.includes("Reachable") || !table.textContent.includes("Observed")) {
      throw new Error("The table footer or device statuses did not render");
    }
    const tableHead = table.querySelector("thead");
    const initialHeadTop = tableHead.getBoundingClientRect().top;
    table.scrollTop = table.scrollHeight;
    if (!table.scrollTop || Math.abs(tableHead.getBoundingClientRect().top - initialHeadTop) > 1) {
      throw new Error("The table header did not stay visible while scrolling results");
    }
    rowsPerPage.value = "12";
    rowsPerPage.dispatchEvent(new Event("change", { bubbles: true }));
    await wait(() => table.querySelectorAll("tbody tr").length === 12, "Changing rows per page did not update results");
    tableCard.querySelector('[aria-label="Next page"]').click();
    await wait(() => tableCard.textContent.includes("Showing 13–14 of 14") &&
      table.querySelector("tbody tr")?.cells[1].textContent.trim() === "13", "Next page did not preserve row numbering");
    tableCard.querySelector('[aria-label="Previous page"]').click();
    await wait(() => tableCard.textContent.includes("Showing 1–12 of 14"), "Previous page did not restore the first set of results");

    const content = tableCard.parentElement;
    const panelBounds = panel.getBoundingClientRect();
    const tableBounds = table.getBoundingClientRect();
    if (tableBounds.right > panelBounds.right || panelBounds.right > document.documentElement.clientWidth) {
      throw new Error("Discovery results overflow the viewport");
    }
    if (content.scrollHeight > content.clientHeight + 1 || tableCard.getBoundingClientRect().bottom > panelBounds.bottom + 1) {
      throw new Error("Discovery results made the Device Management body scroll or pushed the footer out of view");
    }
    if (matchMedia("(max-width: 767px)").matches) {
      table.scrollLeft = table.scrollWidth;
      if (!table.scrollLeft || backButton.getBoundingClientRect().bottom > panelBounds.top) {
        throw new Error("Mobile discovery scrolling or Back button placement is incorrect");
      }
    }
    const addDialog = () => document.querySelector("dialog[open]");
    const input = (name) => addDialog()?.querySelector(`input[name="${name}"]`);
    const enterCredentials = () => {
      editInput(input("username"), fixtureCredentials.username);
      editInput(input("password"), fixtureCredentials.password);
    };
    addDevice("10.42.6.20").click();
    await wait(() => input("ip")?.value === "10.42.6.20" && input("name")?.value === "Camera_10_42_6_20", "Camera popup did not prefill the discovered device");
    enterCredentials();
    click("Auto-detect");
    await wait(() => input("path")?.value === "/live/ch0", "The camera stream path was not auto-detected");
    click("Cancel");
    await wait(() => !addDialog(), "The camera popup did not close");

    addDevice("10.42.6.22").click();
    await wait(() => input("ip")?.value === "10.42.6.22" && input("path"), "Manual RTSP path was unavailable for the device without ONVIF");
    if (button("Auto-detect")) throw new Error("A device without ONVIF exposed the auto-detect action");
    click("Cancel");
    await wait(() => !addDialog(), "The manual stream popup did not close");

    addDevice("10.42.6.21").click();
    await wait(() => input("port")?.value === "8554" && input("name")?.value === "NVR_10_42_6_21", "Recorder popup did not prefill the discovered name and port");
    if (input("password").value) throw new Error("The recorder popup retained credentials from the camera popup");
    enterCredentials();
    click("Auto-detect");
    await wait(() => addDialog()?.querySelector("select")?.options.length === 3, "The recorder stream chooser did not list the detected profiles");
    const profile = addDialog().querySelector("select");
    profile.value = "1";
    profile.dispatchEvent(new Event("change", { bubbles: true }));
    await wait(() => input("path")?.value === "/cam/realmonitor?channel=2&subtype=0" && input("port")?.value === "8554", "Choosing a recorder profile did not fill the channel path and port");
    editInput(input("subPath"), "/cam/realmonitor?channel=2&subtype=1");
    click("Add Device");
    await wait(() => !addDialog() && addedStreams.length === 1, "Saving the selected recorder stream did not create a device");
    const savedSource = new URL(addedStreams[0].rtsp_url);
    if (streamLookups[1]?.job_id !== "found" || streamLookups[1]?.devices[0]?.id !== "camera-fixture-1" ||
      savedSource.hostname !== "10.42.6.21" || savedSource.port !== "8554" || savedSource.searchParams.get("channel") !== "2" ||
      decodeURIComponent(savedSource.password) !== fixtureCredentials.password ||
      new URL(addedStreams[0].rtsp_sub_url).searchParams.get("subtype") !== "1") {
      throw new Error("The added device did not use the selected recorder, stream paths, and credentials");
    }
    if (text("0 selected") || button("Verify Selected")) {
      throw new Error("The selection bar appeared with no selected devices");
    }
    const deviceCheckbox = panel.querySelector('input[aria-label="Select 10.42.6.20"]');
    deviceCheckbox.click();
    await wait(() => button("Verify Selected")?.disabled === false, "Verification did not appear after selection");
    click("Clear selection");
    await wait(() => !button("Verify Selected") && !text("0 selected"), "The selection bar did not hide after clearing selection");
    deviceCheckbox.click();
    await wait(() => button("Verify Selected")?.disabled === false, "Verification did not appear after reselection");
    click("Verify Selected");
    await wait(() => panel.querySelector('input[name="password"]'), "Inline verification form did not open");

    click("Back to Device Management");
    await wait(() => !discoveryPanel() && deviceRow()?.querySelector('input[type="checkbox"]').checked, "Back did not restore the device table and its selection");
    if (!text("NVR_10_42_6_21")) throw new Error("The added stream was missing from Device Management");
    if (!layout.isConnected || deviceRow().closest("table").parentElement.parentElement !== deviceContainer) {
      throw new Error("Switching views replaced the application layout or device container");
    }
    click("Auto Network Discovery");
    await wait(() => discoveryPanel() && text("10.42.6.20"), "Discovery did not restore the last scan");
    if (panel.isConnected || document.querySelector('input[name="password"]')) {
      throw new Error("Reopened discovery retained the old panel or credential form");
    }
    const interfaceSelect = () => discoveryPanel()?.querySelector('select[name="networkInterface"]');
    await wait(() => interfaceSelect()?.options.length === 2, "Multiple approved interfaces could not be selected");
    interfaceSelect().value = "wifi";
    interfaceSelect().dispatchEvent(new Event("change", { bubbles: true }));
    await wait(() => {
      const currentPanel = discoveryPanel();
      return currentPanel?.querySelector('input[name="startIp"]')?.value === "10.42.8.40" &&
        currentPanel.querySelector('input[name="endIp"]')?.value === "10.42.8.41";
    }, "Changing interface did not fill both addresses in the approved /31 range");
    await wait(() => button("Rescan") && !button("Rescan").disabled, "Rescan did not enable on the second interface");
    click("Rescan");
    await wait(() => submittedScans[3]?.scope_id === "wifi" && submittedScans[3]?.mode === "onvif", "Scan did not use the available mode for the second interface");
    await wait(() => button("Scanning…"), "The scan did not enter its active state");
    await wait(() => button("Rescan") && !button("Rescan").disabled, "The scan did not exit its active state after completion");
    runningJob = status("existing", "running", 0);
    click("Rescan");
    await stopRecoveredScan();
    if (busyResponses !== 1) throw new Error("The scan did not recover from the server's busy response");
    document.body.dataset.discoverySmoke = "passed";
  } catch (error) {
    document.body.dataset.discoverySmoke = error.message;
  }
}

const index = await readFile(join(root, "index.html"), "utf8");
const html = index.replace("</head>", `<script>(${smoke.toString()})();</script></head>`);
const mime = { ".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".png": "image/png", ".jpeg": "image/jpeg" };
const server = createServer(async (request, reply) => {
  const pathname = new URL(request.url, "http://127.0.0.1").pathname;
  if (pathname === "/add-camera") {
    reply.writeHead(200, { "Content-Type": "text/html" }).end(html);
    return;
  }
  const asset = resolve(root, `.${pathname}`);
  if (!asset.startsWith(`${root}${sep}`)) {
    reply.writeHead(404).end();
    return;
  }
  try {
    const content = await readFile(asset);
    const suffix = asset.slice(asset.lastIndexOf("."));
    reply.writeHead(200, { "Content-Type": mime[suffix] || "application/octet-stream" }).end(content);
  } catch {
    reply.writeHead(404).end();
  }
});
server.listen(0, "127.0.0.1");
await once(server, "listening");
const child = spawn(chromium, ["--headless=new", "--disable-gpu", "--no-first-run", "--disable-background-networking",
  "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
  `--user-data-dir=${profile}`, "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
  "about:blank"], { windowsHide: true, stdio: ["ignore", "ignore", "pipe"] });
let diagnostics = "";
child.stderr.on("data", (data) => { diagnostics += String(data); });
const waitFor = async (check, failure) => {
  for (let attempt = 0; attempt < 150 && child.exitCode === null; attempt += 1) {
    const value = await check();
    if (value) return value;
    await new Promise((next) => setTimeout(next, 100));
  }
  throw new Error(`${failure}\n${diagnostics.slice(-1500)}`);
};

let socket;
try {
  const port = await waitFor(async () => {
    try { return (await readFile(join(profile, "DevToolsActivePort"), "utf8")).split(/\r?\n/)[0]; }
    catch (error) { if (error.code !== "ENOENT") throw error; }
  }, "Chromium did not open its local test connection");
  const tabs = await fetch(`http://127.0.0.1:${port}/json/list`, { signal: AbortSignal.timeout(5000) }).then((reply) => reply.json());
  const tab = tabs.find(({ type }) => type === "page");
  assert(tab, "Chromium did not create a test page");
  socket = new WebSocket(tab.webSocketDebuggerUrl);
  await once(socket, "open", { signal: AbortSignal.timeout(5000) });
  let sequence = 0;
  const command = async (method, params) => {
    const id = ++sequence;
    socket.send(JSON.stringify({ id, method, params }));
    const signal = AbortSignal.timeout(5000);
    for (;;) {
      const [event] = await once(socket, "message", { signal });
      const reply = JSON.parse(event.data);
      if (reply.id === id) return reply.result;
    }
  };
  for (const layout of [
    { name: "desktop", width: 1280, height: 600 },
    { name: "mobile", width: 390, height: 844 },
    { name: "resume", width: 1280, height: 800 },
  ]) {
    const query = `?layout=${layout.name}`;
    await command("Emulation.setDeviceMetricsOverride", {
      width: layout.width, height: layout.height, deviceScaleFactor: 1, mobile: layout.name === "mobile",
    });
    await command("Page.navigate", { url: `http://127.0.0.1:${server.address().port}/add-camera${query}` });
    const outcome = await waitFor(async () => (await command("Runtime.evaluate", {
      expression: `location.search === ${JSON.stringify(query)} ? document.body?.dataset.discoverySmoke : null`,
      returnByValue: true,
    }))?.result.value, `${layout.name} discovery smoke did not complete`);
    assert.equal(outcome, "passed", outcome);
    console.log(`${layout.name} discovery browser smoke passed`);
  }
} finally {
  socket?.close();
  child.kill();
  server.close();
}
