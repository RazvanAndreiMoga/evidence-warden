import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// The API behind the page during development: `warden serve`, or the live API with its key.
const target = process.env.API_URL ?? "http://127.0.0.1:8000";
const headers = { "x-origin-key": process.env.ORIGIN_KEY ?? "" };
const proxy = { "/api": { target, headers }, "/mcp": { target, headers } };

export default defineConfig({
  plugins: [react()],
  // The page's security policy allows no data: URLs, so nothing is inlined.
  build: { assetsInlineLimit: 0, target: "es2023" },
  server: { proxy },
  preview: { proxy },
  test: { environment: "jsdom", restoreMocks: true, setupFiles: ["src/test-setup.ts"] },
});
