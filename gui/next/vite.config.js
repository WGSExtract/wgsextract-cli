import { defineConfig } from "vite";
import { svelte } from "@sveltejs/vite-plugin-svelte";

export default defineConfig({
  base: "/next/",
  define: { __WGSE_LIBRARY_EDITS__: "false", __WGSE_REAL_PREVIEW__: "false" },
  plugins: [svelte()],
});
