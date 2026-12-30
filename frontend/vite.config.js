import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

const loopbackPeers = new Set(["127.0.0.1", "::1", "::ffff:127.0.0.1"]);

export default defineConfig({
  plugins: [react(), tailwindcss()],
  
  server: {
    host: "0.0.0.0",   // 🔥 allow access from network & public IP
    port: 5173,        // default port
    strictPort: true,  // ensures it doesn’t auto-change
    proxy: {
      "^/api/v1(?:/|$)": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
        bypass(request) {
          // The dev server listens on all interfaces. Keep this API bridge local.
          if (!loopbackPeers.has(request.socket.remoteAddress)) return false;
        },
      },
    },
  },
});
