import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: ".",
  testMatch: "screenshots.ts",
  use: { baseURL: process.env.WEB_URL ?? "http://127.0.0.1:13000", locale: "vi-VN" },
  projects: [{ name: "chromium", use: { browserName: "chromium" } }],
});
