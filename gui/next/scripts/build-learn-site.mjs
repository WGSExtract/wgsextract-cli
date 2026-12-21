// Render the Learn lessons and glossary for the project website.
// Usage: node scripts/build-learn-site.mjs OUTPUT.json [--locale en] [--site-root ../] [--client-dir DIR]
// Writes {locale, modules, pages: [{path, title, description, body, css, scripts}]}; the site build wraps each page in its
// chrome. --client-dir also builds the island scripts the pages load (learn-<island>.js) into DIR.
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { gzipSync } from "node:zlib";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { svelte } from "@sveltejs/vite-plugin-svelte";
import { build, createServer } from "vite";
import { loadLocaleCatalogue } from "./locale-catalogues.mjs";
import { lucideDirectImports } from "./lucide-direct.mjs";

const root = fileURLToPath(new URL("..", import.meta.url));
const { values, positionals } = parseArgs({
  allowPositionals: true,
  options: {
    locale: { type: "string", default: "en" },
    "site-root": { type: "string", default: "../" },
    "desktop-only": { type: "string", default: "in the desktop app" },
    "client-dir": { type: "string" },
  },
});
const [output] = positionals;
if (!output) {
  console.error(
    "usage: node scripts/build-learn-site.mjs OUTPUT.json [--locale en] [--site-root ../] [--client-dir DIR]"
  );
  process.exit(2);
}

const define = { __WGSE_DEV_BUILD__: "false" };
const siteExternalLinkPath = path.join(root, "src/routes/learn/SiteExternalLink.svelte");
// The website renders and hydrates SiteExternalLink wherever Learn uses ExternalLink, so neither the pages
// nor their scripts carry the desktop's consent-gated link button or its daemon client.
const siteExternalLink = {
  name: "learn-site-external-link",
  enforce: "pre",
  resolveId: (id) => (id.endsWith("/ExternalLink.svelte") ? siteExternalLinkPath : undefined),
};
// Include both the server-rendered lessons and the browser islands in the routing regression.
const repository = path.resolve(root, "../..");
const modules = new Set();
const recordModules = {
  name: "learn-site-modules",
  transform(_code, id) {
    if (!path.isAbsolute(id)) return;
    const file = path.relative(repository, id.split("?")[0]).split(path.sep).join("/");
    if (file.startsWith("gui/") && !file.includes("/node_modules/")) modules.add(file);
  },
};
const server = await createServer({
  root,
  configFile: false,
  logLevel: "warn",
  appType: "custom",
  server: { middlewareMode: true, hmr: false, watch: null },
  define,
  optimizeDeps: { noDiscovery: true, entries: [] },
  ssr: { optimizeDeps: { noDiscovery: true } },
  // Injected component CSS lets render() return each component's styles for the website pages.
  plugins: [recordModules, siteExternalLink, lucideDirectImports(), svelte({ compilerOptions: { css: "injected" } })],
});
// One classic script per island (no modules, no imports at run time), so the pages also work from file://.
async function buildIslandScript(name, module, outDir) {
  const entryId = "\0learn-island-entry";
  const fileName = `learn-${name}.js`;
  await build({
    root,
    configFile: false,
    logLevel: "warn",
    mode: "production",
    define: { ...define, "process.env.NODE_ENV": JSON.stringify("production") },
    // The SSR server above sets NODE_ENV to development, so name the production conditions here.
    resolve: { conditions: ["module", "browser", "production"] },
    plugins: [
      {
        name: "learn-island-entry",
        enforce: "pre",
        // Vite resolves the library entry against the root, so match the name at the end of the path.
        resolveId: (id) => (id.endsWith("learn-island-entry") ? entryId : undefined),
        load: (id) =>
          id === entryId
            ? `import Island from "/src/routes/learn/${module}";\n` +
              `import { hydrateLearnIsland } from "/src/routes/learn/site-client.ts";\n` +
              `hydrateLearnIsland(${JSON.stringify(name)}, Island);\n`
            : undefined,
      },
      recordModules,
      siteExternalLink,
      lucideDirectImports(),
      // The pages already carry the component CSS from the server render.
      svelte({ compilerOptions: { css: "external" }, emitCss: false }),
    ],
    build: {
      outDir,
      emptyOutDir: false,
      copyPublicDir: false,
      lib: { entry: "learn-island-entry", formats: ["iife"], name: "learnIsland", fileName: () => fileName },
    },
  });
  const bytes = readFileSync(path.join(outDir, fileName));
  return { fileName, bytes: bytes.length, gzip: gzipSync(bytes).length };
}

try {
  const { renderLearnSite } = await server.ssrLoadModule("/src/routes/learn/site-render.ts");
  const catalogue = await loadLocaleCatalogue(values.locale);
  const pages = renderLearnSite({
    locale: values.locale,
    catalogue,
    siteRoot: values["site-root"],
    desktopOnly: values["desktop-only"],
  });
  if (values["client-dir"]) {
    const { learnIslands } = await server.ssrLoadModule("/src/routes/learn/site-islands.ts");
    const outDir = path.resolve(values["client-dir"]);
    for (const [name, island] of Object.entries(learnIslands)) {
      const script = await buildIslandScript(name, island.module, outDir);
      console.log(`Learn island script: ${script.fileName} ${script.bytes} bytes (${script.gzip} gzip)`);
    }
  }
  mkdirSync(path.dirname(path.resolve(output)), { recursive: true });
  writeFileSync(output, `${JSON.stringify({ locale: values.locale, modules: [...modules].sort(), pages }, null, 1)}\n`);
  console.log(`Learn website pages: ${pages.length} (${values.locale}) -> ${output}`);
} finally {
  await server.close();
}
