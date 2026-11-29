import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// Where the dev/preview /bridge-api proxy points, as a URL. Defaults to the
// bridge on this host; set BRIDGE_PROXY_TARGET=http://<edge>:8891 for another box.
const BRIDGE_PROXY_TARGET = process.env.BRIDGE_PROXY_TARGET || 'http://127.0.0.1:8891';

export default defineConfig({
  plugins: [react()],
  server: {
    host: true, port: 5173,
    // dev-only equivalent of the pod's /bridge-api/ nginx proxy, so
    // `npm run dev` works the same as the deployed UI (the edge box must be on the LAN).
    proxy: {
      '/bridge-api': {
        target: BRIDGE_PROXY_TARGET,
        changeOrigin: true,
        rewrite: (p) => p.replace(/^\/bridge-api/, ''),
      },
    },
  },
  preview: {
    host: true, port: 8088,
    proxy: {
      '/bridge-api': {
        target: BRIDGE_PROXY_TARGET,
        changeOrigin: true,
        rewrite: (p) => p.replace(/^\/bridge-api/, ''),
      },
    },
  },
  // The live plane calls the bridge through the SAME ORIGIN via the nginx
  // reverse proxy (/bridge-api/ -> <edge>:8891). No cross-origin, no CORS, no
  // mixed content (the SPA and the bridge API are served under one host/port).
  build: { outDir: 'dist', chunkSizeWarningLimit: 1500 },
});
