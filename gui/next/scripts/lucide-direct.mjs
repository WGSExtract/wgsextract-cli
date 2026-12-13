import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const BARREL_IMPORT_RE = /import\s*\{([^}]+)\}\s*from\s*["']@lucide\/svelte["']\s*;?/g;

function parseIconExports(relPath, map) {
  const fullPath = fileURLToPath(new URL(`../node_modules/@lucide/svelte/dist/${relPath}`, import.meta.url));
  const source = readFileSync(fullPath, "utf8");
  for (const match of source.matchAll(
    /default\s+as\s+([A-Za-z0-9_]+)\s*\}\s*from\s*["'](?:\.\.\/icons\/|\.\/)([^"']+)["']/g
  )) {
    const slug = match[2].replace(/\.(?:svelte|js)$/, "");
    map.set(match[1], `@lucide/svelte/icons/${slug}`);
  }
}

function loadIconMap() {
  const map = new Map();
  parseIconExports("icons/index.js", map);
  parseIconExports("aliases/aliases.js", map);
  return map;
}

/**
 * Rewrites `@lucide/svelte` barrel imports into direct icon component imports so
 * Vite transforms only the icons actually used instead of all ~4,600 Lucide modules.
 */
export function lucideDirectImports() {
  let iconMap;
  return {
    name: "lucide-direct-imports",
    apply: "build",
    enforce: "pre",
    transform(code, id) {
      if (id.includes("node_modules") || !code.includes("@lucide/svelte")) return null;
      iconMap ??= loadIconMap();
      let changed = false;
      const rewritten = code.replace(BARREL_IMPORT_RE, (full, specifiers) => {
        const parts = specifiers
          .split(",")
          .map((item) => item.trim())
          .filter(Boolean);
        if (!parts.length) return full;
        const lines = [];
        for (const part of parts) {
          if (/^type\s+/.test(part)) return full;
          const m = /^([A-Za-z0-9_]+)(?:\s+as\s+([A-Za-z0-9_]+))?$/.exec(part);
          if (!m) return full;
          const target = iconMap.get(m[1]);
          if (!target) return full;
          lines.push(`import ${m[2] ?? m[1]} from "${target}";`);
        }
        changed = true;
        return lines.join("\n");
      });
      return changed ? { code: rewritten, map: null } : null;
    },
  };
}
