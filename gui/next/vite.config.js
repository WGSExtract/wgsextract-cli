import { defineConfig } from "vite";
import { svelte } from "@sveltejs/vite-plugin-svelte";
import { localeCatalogues } from "./scripts/locale-catalogues.mjs";
import { lucideDirectImports } from "./scripts/lucide-direct.mjs";

export default defineConfig({
  base: "/next/",
  define: { __WGSE_LIBRARY_EDITS__: "false", __WGSE_REAL_PREVIEW__: "false", __WGSE_MOCK_GUIDED__: "false" },
  // Client-only SPA: skip unused SSR Svelte dependency pre-bundling that delays dev server startup (#2133).
  ssr: { optimizeDeps: { exclude: ["svelte"] } },
  plugins: [lucideDirectImports(), svelte(), localeCatalogues()],
});
