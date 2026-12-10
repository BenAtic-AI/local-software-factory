import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  build: {
    outDir: "../src/local_factory/static",
    emptyOutDir: true,
  },
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: {
      // Keep the browser's Host and Origin paired for the backend's CSRF check.
      "/api": { target: "http://127.0.0.1:8080", changeOrigin: false },
    },
  },
  preview: { host: "127.0.0.1" },
});
