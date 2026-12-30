import apiClient from "./apiClient";

const base = "/discovery";

export default {
  interfaces: () => apiClient.get(`${base}/interfaces`),
  recent: () => apiClient.get(`${base}/jobs`),
  start: (body) => apiClient.post(`${base}/jobs`, body),
  status: (id) => apiClient.get(`${base}/jobs/${id}`),
  results: (id, params) => apiClient.get(`${base}/jobs/${id}/results`, params),
  cancel: (id) => apiClient.post(`${base}/jobs/${id}/cancel`),
  verify: (body) => apiClient.post(`${base}/devices/verify`, body),
  detectStreams: (body) => apiClient.post(`${base}/devices/stream-profiles`, body),
};
