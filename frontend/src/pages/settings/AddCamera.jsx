import { useState, useEffect, useCallback, useRef } from "react";
import { useOutletContext } from "react-router-dom";
import CameraTable from "../../components/cameras/CameraTable";
import CameraHeader from "../../components/cameras/CameraHeader";
import cameraService from "../../api/cameraService";
import nvrService from "../../api/nvrService";
import { isAdmin } from "../../api/userService";
import AddCameraModal from "../../components/cameras/AddCameraModal";
import NetworkDiscoveryPanel from "../../components/cameras/NetworkDiscoveryPanel";
import CameraDetailsDrawer from "../../components/cameras/CameraDetailsDrawer";
import { AnimatePresence } from "framer-motion";
import { useLiveStreaming } from "../../context/LiveStreamingContext";

// Map a backend CameraResponse (snake_case) into the row shape the table renders.
function mapCamera(cam) {
  return {
    id: cam.id,
    name: cam.name,
    ip: cam.ip_address || "—",
    // Which recorder this row belongs to, and which channel of it. Needed
    // because one public IP can front several NVRs on different ports, so the
    // IP is not enough to tell them apart.
    nvrId: cam.nvr_id ?? null,
    channel: cam.channel ?? null,
    status: cam.active === false ? "offline" : cam.healthy || cam.stream_state === "registered" ? "online" : "offline",
    cameraType: cam.camera_type || "—",
    visible: cam.active !== false,
  };
}

// Numeric-aware string compare: "Ch-2" sorts before "Ch-10", "NVR-01" before
// "NVR-10" — plain lexicographic order does not do that.
const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

/**
 * Deterministic row order for the device table, independent of the order the
 * API happens to return (the list endpoint is cached for ~60 s, so a fresh
 * insert can arrive in the middle of the list):
 *   1. standalone cameras (no recorder) first,
 *   2. then one group per NVR, ordered by NVR name,
 *   3. inside a group: channel 1, 2, 3 ... 10, 11 (numeric, not lexicographic),
 *   4. finally the camera name.
 * The database ids are never used for ordering — they are presentation-only
 * here and must not affect anything else.
 */
function compareCameras(a, b, nvrMap) {
  const aNvr = a.nvrId != null ? nvrMap[a.nvrId] : undefined;
  const bNvr = b.nvrId != null ? nvrMap[b.nvrId] : undefined;
  const aGrouped = aNvr !== undefined;
  const bGrouped = bNvr !== undefined;

  if (aGrouped !== bGrouped) return aGrouped ? 1 : -1;

  if (aGrouped && bGrouped) {
    const byNvrName = collator.compare(aNvr?.name || "", bNvr?.name || "");
    if (byNvrName !== 0) return byNvrName;
    if (a.nvrId !== b.nvrId) return a.nvrId - b.nvrId;
    // Rows whose channel is unknown sort after the numbered channels.
    const toChannel = (c) =>
      c != null && c !== "" && !Number.isNaN(Number(c))
        ? Number(c)
        : Number.MAX_SAFE_INTEGER;
    const aCh = toChannel(a.channel);
    const bCh = toChannel(b.channel);
    if (aCh !== bCh) return aCh - bCh;
  }

  return collator.compare(a.name || "", b.name || "");
}

function Addcamera({ onBack }) {
  const [status, setStatus] = useState("all");
  const [search, setSearch] = useState("");
  const [selectedIds, setSelectedIds] = useState([]);
  const [cameras, setCameras] = useState([]);
  const [nvrIds, setNvrIds] = useState(new Set());
  const [nvrMap, setNvrMap] = useState({});

  const [showModal, setShowModal] = useState(false);
  const [showDiscovery, setShowDiscovery] = useState(false);
  const deviceHeading = useRef(null);
  const [activeDetailCamera, setActiveDetailCamera] = useState(null);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [editingCamera, setEditingCamera] = useState(null);

  const { setIsPageBlurred } = useOutletContext() || {};
  const { refreshCameras } = useLiveStreaming();

  const loadCameras = useCallback(async () => {
    setIsRefreshing(true);
    try {
      const list = await cameraService.list();
      setCameras(Array.isArray(list) ? list.map(mapCamera) : []);
      setSelectedIds([]);
    } catch (err) {
      console.error("Failed to load cameras", err);
      setCameras([]);
    } finally {
      setIsRefreshing(false);
    }
  }, []);

  useEffect(() => {
    loadCameras();
  }, [loadCameras]);

  // Load NVR list so channel rows can be traced back to their recorder.
  // Keyed by id, never by ip_address: several NVRs can share one public IP.
  useEffect(() => {
    nvrService.list().then((list) => {
      if (Array.isArray(list)) {
        const map = {};
        list.forEach((n) => { map[n.id] = n; });
        setNvrIds(new Set(list.map((n) => n.id)));
        setNvrMap(map);
      }
    }).catch(() => {});
  }, []);

  useEffect(() => {
    if (setIsPageBlurred) {
      setIsPageBlurred(showModal);
    }
    return () => setIsPageBlurred?.(false);
  }, [showModal, setIsPageBlurred]);

  const handleRefresh = () => {
    loadCameras();
  };

  const handleSyncChannels = async (camera) => {
    const nvr = nvrMap[camera.nvrId];
    if (!nvr) return;
    try {
      await nvrService.discoverCameras(nvr.id, { maxChannels: nvr.no_of_channels || 16 });
      loadCameras();
      refreshCameras?.();
    } catch (err) {
      alert("Failed to sync channels: " + (err.message || "Unknown error"));
    }
  };

  const toggleVisibility = (id) => {
    setCameras((prev) =>
      prev.map((cam) =>
        cam.id === id ? { ...cam, visible: !cam.visible } : cam,
      ),
    );
  };

  const handleDelete = async (id) => {
    try {
      await cameraService.remove(id);
    } catch (err) {
      console.error("Failed to delete camera", err);
      alert("Failed to delete camera: " + (err.message || "Unknown error"));
      return;
    }
    setCameras((prev) => prev.filter((cam) => cam.id !== id));
    setSelectedIds((prev) => prev.filter((sid) => sid !== id));
    if (activeDetailCamera?.id === id) setActiveDetailCamera(null);
    refreshCameras?.();
  };

  const handleBulkDelete = async () => {
    const results = await Promise.allSettled(
      selectedIds.map((id) => cameraService.remove(id)),
    );
    const deleted = selectedIds.filter((_, i) => results[i].status === "fulfilled");
    setCameras((prev) => prev.filter((cam) => !deleted.includes(cam.id)));
    if (deleted.includes(activeDetailCamera?.id)) setActiveDetailCamera(null);
    setSelectedIds([]);
    refreshCameras?.();
    if (deleted.length < selectedIds.length) alert("Failed to delete some cameras.");
  };

  const toggleSelect = (id) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((sid) => sid !== id) : [...prev, id],
    );
  };

  const toggleSelectAll = (ids) => {
    setSelectedIds(selectedIds.length === ids.length ? [] : ids);
  };

  const handleAddCamera = (newCamera) => {
    if (newCamera) {
      // The API answers with a raw snake_case camera; map it into the table's
      // row shape so it renders (and sorts) exactly like the loaded rows
      // instead of being prepended as a half-formed object.
      setCameras((prev) => [mapCamera(newCamera), ...prev]);
    } else {
      loadCameras();
    }
    refreshCameras?.();
  };

  const handleEditCamera = (updatedCamera) => {
    setCameras((prev) =>
      prev.map((cam) => (cam.id === updatedCamera.id ? updatedCamera : cam)),
    );
    setEditingCamera(null);
  };

  const openEditModal = (camera) => {
    setEditingCamera(camera);
    setShowModal(true);
  };

  const closeModal = () => {
    setShowModal(false);
    setEditingCamera(null);
  };

  const openDiscovery = () => {
    setActiveDetailCamera(null);
    setShowDiscovery(true);
  };

  const backToDevices = () => {
    setShowDiscovery(false);
    deviceHeading.current?.focus({ preventScroll: true });
  };

  // Filter first, then sort: the serial number column is derived from the
  // position in THIS array, so it renumbers itself after every add, edit,
  // delete, search or filter — no refetch, no page reload.
  const filteredCameras = cameras
    .filter((cam) => {
      const matchStatus = status === "all" || cam.status === status;
      const matchSearch =
        cam.name.toLowerCase().includes(search.toLowerCase()) ||
        cam.ip.includes(search);
      return matchStatus && matchSearch;
    })
    .sort((a, b) => compareCameras(a, b, nvrMap));

  const detailedCameraData = cameras.find(
    (c) => c.id === activeDetailCamera?.id,
  );

  return (
    <div className="h-full flex flex-col overflow-hidden">
      <div className={`flex min-h-[3rem] shrink-0 justify-between border-b border-[var(--border-color)] bg-[var(--card-bg)] px-4 py-2.5 md:h-12 md:py-0 ${showDiscovery ? "flex-wrap items-center gap-2" : "flex-col items-stretch gap-2 sm:flex-row sm:items-center sm:gap-0"}`}>
        <CameraHeader
          headingRef={deviceHeading}
          onBackToDevices={showDiscovery ? backToDevices : undefined}
          search={search}
          setSearch={setSearch}
          status={status}
          setStatus={setStatus}
          selectedIds={selectedIds}
          handleBulkDelete={handleBulkDelete}
          onAddClick={() => setShowModal(true)}
          onDiscoveryClick={isAdmin() ? openDiscovery : undefined}
          onRefresh={handleRefresh}
          isRefreshing={isRefreshing}
          onBack={onBack}
          cameraCount={cameras.length}
        />
      </div>

      <div className="flex-1 min-h-0 min-w-0 flex flex-col overflow-hidden mx-2 my-2">
        <div
          className={`min-h-0 min-w-0 flex flex-col transition-opacity duration-200 ${showDiscovery ? "flex-1" : "h-auto"} ${!showDiscovery && isRefreshing ? "opacity-40 pointer-events-none" : ""}`}
        >
          {!showDiscovery && <CameraTable
            cameras={filteredCameras}
            toggleVisibility={toggleVisibility}
            handleDelete={handleDelete}
            onEdit={openEditModal}
            selectedIds={selectedIds}
            toggleSelect={toggleSelect}
            toggleSelectAll={toggleSelectAll}
            onRowDetailsClick={(cam) => setActiveDetailCamera(cam)}
            activeDetailCamera={activeDetailCamera}
            nvrIds={nvrIds}
            onSyncChannels={handleSyncChannels}
          />}
          <NetworkDiscoveryPanel active={showDiscovery} onAddCamera={handleAddCamera} />
        </div>

        {!showDiscovery && <AnimatePresence>
          {detailedCameraData && (
            <CameraDetailsDrawer
              camera={detailedCameraData}
              onClose={() => setActiveDetailCamera(null)}
            />
          )}
        </AnimatePresence>}
      </div>

      <AddCameraModal
        isOpen={showModal}
        onClose={closeModal}
        onSave={editingCamera ? handleEditCamera : handleAddCamera}
        editingCamera={editingCamera}
      />
    </div>
  );
}

export default Addcamera;
