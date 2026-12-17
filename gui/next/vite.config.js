import { fileURLToPath, URL } from "node:url";
import { defineConfig } from "vite";
import { svelte } from "@sveltejs/vite-plugin-svelte";
import { resolveDevBuildInfo } from "./scripts/dev-build-info.mjs";
import { localeCatalogues } from "./scripts/locale-catalogues.mjs";
import { lucideDirectImports } from "./scripts/lucide-direct.mjs";

const root = fileURLToPath(new URL(".", import.meta.url));

export default defineConfig(({ command, mode }) => ({
  base: "/next/",
  define: {
    __WGSE_LIBRARY_EDITS__: "false",
    __WGSE_REAL_PREVIEW__: "false",
    __WGSE_MOCK_GUIDED__: "false",
    __WGSE_DEV_BUILD__: JSON.stringify(resolveDevBuildInfo({ command, mode, cwd: root })),
  },
  // Client-only SPA: skip unused SSR Svelte dependency pre-bundling that delays dev server startup (#2133).
  ssr: { optimizeDeps: { exclude: ["svelte"] } },
  plugins: [lucideDirectImports(), svelte(), localeCatalogues()],
}));
