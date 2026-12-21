import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test, { before, describe } from "node:test";
import { fileURLToPath } from "node:url";
import { ensureWgsextractd } from "../scripts/wgsextractd-bin.mjs";
import { loadLocalizedBundleFixture } from "./manifest-fixture.mjs";
import { findExecutableOnPath } from "./support/path-lookup.mjs";
import { runTestBundle } from "./support/test-bundle-runner.mjs";

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const examples = [
  {
    id: "git-helper",
    directory: "GitHelper",
    requiredTools: ["git"],
    outputFiles: [],
  },
  {
    id: "curl-workbench",
    directory: "CurlWorkbench",
    requiredTools: ["curl"],
    outputFiles: ["downloaded-payload.txt"],
  },
  {
    id: "ffmpeg-media",
    directory: "FFmpegMedia",
    requiredTools: ["ffmpeg", "ffprobe"],
    outputFiles: ["test-video.mp4", "test-video-copy.mp4"],
  },
  {
    id: "imagemagick-tools",
    directory: "ImageMagickTools",
    requiredTools: ["magick"],
    outputFiles: ["sample.png", "sample-small.png", "sample-stripped.png"],
  },
];

describe("example bundles", { concurrency: true }, () => {
  test("generic example bundles expose multiple pages", async () => {
    await Promise.all(examples.map(async (example) => {
      const { manifest } = await loadLocalizedBundleFixture("en", repoRoot, exampleRoot(example));

      assert.equal(manifest.id, example.id);
      assert.ok(
        manifest.pages.length >= 2,
        `${example.directory} should expose multiple pages`,
      );
    }));
  });

  test("#1975 shipped WGS Extract opens on BAM/CRAM without a bundle switcher", async () => {
    const [{ shouldRenderInPageBundleLoader }, { visiblePages }, { manifest }] = await Promise.all([
      import("../dist/web/src/client/platform.js"),
      import("../dist/shared/ui-mode.js"),
      loadLocalizedBundleFixture("en", repoRoot, path.join(repoRoot, "examples", "WGSExtract")),
    ]);
    assert.equal(visiblePages(manifest, "basic")[0]?.id, "datasets");
    assert.equal(shouldRenderInPageBundleLoader(manifest.hideBundleLoader, {}), false);
  });

  describe("smoke plans", { concurrency: true }, () => {
    const hasRunnableSmokeTest = examples.some((example) =>
      example.requiredTools.every((tool) => findExecutableOnPath(tool)),
    );
    let cachedDaemon;

    before(() => {
      if (hasRunnableSmokeTest) {
        cachedDaemon = ensureWgsextractd();
      }
    });

    for (const example of examples) {
      const missingTools = example.requiredTools.filter((tool) => !findExecutableOnPath(tool));
      test(
        `${example.directory} smoke plan runs real CLI actions via wgsextractd test-bundle`,
        { skip: missingTools.length ? `Missing required tools: ${missingTools.join(", ")}` : false },
        async () => {
          const daemonPath = cachedDaemon ?? (cachedDaemon = ensureWgsextractd());
          const bundleRoot = exampleRoot(example);
          const planPath = path.join(bundleRoot, "test-plans", "smoke.json");
          const tempRoot = await mkdtemp(path.join(tmpdir(), `gfc-${example.id}-`));
          const workspaceRoot = path.join(tempRoot, "workspace");
          const reportPath = path.join(tempRoot, "report.json");
          const logPath = path.join(tempRoot, "test.log");

          try {
            const { status, report } = await runTestBundle({
              daemonPath,
              args: [
                "test-bundle",
                "--plan", planPath,
                "--workspace", workspaceRoot,
                "--report", reportPath,
                "--log", logPath,
                "--quiet",
                bundleRoot,
              ],
              reportPath,
              logPath,
            });
            assert.equal(
              status,
              0,
              report.steps.map((step) => `${step.id}: ${step.error ?? "ok"}`).join("\n"),
            );
            assert.equal(report.status, "passed");
            for (const outputFile of example.outputFiles) {
              assert.ok(
                existsSync(path.join(workspaceRoot, outputFile)),
                `${example.directory} should create ${outputFile}`,
              );
            }
          } finally {
            await rm(tempRoot, { recursive: true, force: true });
          }
        },
      );
    }
  });
});

function exampleRoot(example) {
  return path.join(repoRoot, "examples", example.directory);
}
