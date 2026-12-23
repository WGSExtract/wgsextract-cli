import { execFile } from "node:child_process";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { buildWgseIcons } from "../../app/scripts/build-wgse-icons.mjs";
import { buildWebAssets } from "../../app/scripts/build-web-assets.mjs";

const app = fileURLToPath(new URL("../../app/", import.meta.url));

/** Compile browser code and localized fallbacks without Python or a daemon build. */
export async function buildClassicClient() {
  const root = await mkdtemp(path.join(tmpdir(), "wgse-classic-client-"));
  const dispose = () => rm(root, { recursive: true, force: true });
  try {
    await promisify(execFile)(
      process.execPath,
      ["node_modules/typescript/bin/tsc", "-p", "tsconfig.json", "--noCheck", "--outDir", root],
      { cwd: app }
    );
    // These viewer fixtures do not render command certification badges. The
    // normal app build still generates that table; keep this fixture local.
    const generated = path.join(root, "shared/generated");
    await mkdir(generated, { recursive: true });
    await writeFile(path.join(generated, "command-certifications.js"), "export const commandCertifications = {};\n");
    await writeFile(path.join(root, "package.json"), '{"type":"module"}\n');
    await buildWebAssets({ distDir: root, skipIgv: true, skipStyles: true, env: { WGSE_RELEASE_BUILD: "1" } });
    await buildWgseIcons(root);
    return { root, dispose };
  } catch (error) {
    await dispose();
    throw error;
  }
}
