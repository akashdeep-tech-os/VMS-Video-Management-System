// Natural (human) ordering for camera names.
//
// The Live Monitoring / Playback / AI sidebars receive flat camera-name lists
// from the API. A plain Array.sort() is lexicographic, which puts
// "Testing NVR-01-Ch-10" between "…-Ch-1" and "…-Ch-2" and makes the sidebar
// look unarranged. A numeric-aware collator yields
// Ch-1, Ch-2 … Ch-9, Ch-10, Ch-11 and also orders the recorder groups
// (NVR-01 before NVR-02) correctly.
//
// The backend already returns CAMERA_ORDER for these endpoints; sorting here
// too keeps the UI correct regardless of endpoint, database or cache quirks.
const collator = new Intl.Collator(undefined, {
  numeric: true,
  sensitivity: "base",
});

/** Compare two camera names in natural order. */
export function compareCameraNames(a, b) {
  return collator.compare(a || "", b || "");
}

/** Return a NEW array of camera names in natural order (input untouched). */
export function sortCameraNames(names) {
  return [...names].sort(compareCameraNames);
}
