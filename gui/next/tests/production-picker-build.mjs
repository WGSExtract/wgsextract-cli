import { execFileSync } from "node:child_process";
import { cp, mkdir, mkdtemp, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "vite";

const app = fileURLToPath(new URL("../../app/", import.meta.url));
const next = fileURLToPath(new URL("../", import.meta.url));

export async function buildProductionPicker(t) {
  const temp = await mkdtemp(path.join(tmpdir(), "wgse-picker-build-"));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const appRoot = path.join(temp, "app");
  const webRoot = path.join(appRoot, "web");
  const distRoot = path.join(appRoot, "dist");
  const repoRoot = path.dirname(app);
  await mkdir(appRoot);
  await Promise.all([
    symlink(path.join(app, "node_modules"), path.join(appRoot, "node_modules"), "junction"),
    symlink(path.join(repoRoot, "resources"), path.join(temp, "resources"), "junction"),
    ...[
      "package.json",
      "scripts",
      "tests/workspace-fixture.mjs",
      "web/index.html",
      "web/styles",
      "web/vendor/bootstrap-icons",
      "web/viewer.css",
      "web/viewer.html",
    ].map((file) => cp(path.join(app, file), path.join(appRoot, file), { recursive: true })),
  ]);

  // The transport contract is type-only. Normal app builds still generate and
  // check it; browser tests just need the emitted JavaScript.
  const node = (args, cwd) => execFileSync(process.execPath, args, { cwd, stdio: "inherit" });
  node(["node_modules/typescript/bin/tsc", "-p", "tsconfig.json", "--noCheck", "--outDir", distRoot], app);
  // The generated certification table is runtime data, but the picker fixture
  // doesn't render any certified commands. Keep its stand-in out of app/dist.
  const generated = path.join(distRoot, "shared/generated");
  await mkdir(generated, { recursive: true });
  await writeFile(path.join(generated, "command-certifications.js"), "export const commandCertifications = {};\n");
  node(["scripts/build-web-assets.mjs"], appRoot);
  node(["scripts/build-wgse-icons.mjs"], appRoot);
  await build({ root: next, build: { outDir: path.join(distRoot, "next"), emptyOutDir: true } });
  return { appRoot, repoRoot, webRoot, distRoot };
}
