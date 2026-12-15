import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { resolveDevBuildInfo } from "../scripts/dev-build-info.mjs";
import {
  formatBuildAge,
  formatBuildDatetime,
  formatDevBuildLabel,
  formatDevBuildTooltip,
  type DevBuildInfo,
} from "../src/dev-build-bar.ts";

const nextRoot = fileURLToPath(new URL("..", import.meta.url));
const fixedNow = () => new Date("2026-12-15T04:55:12.000Z");

function makeGit(responses: Record<string, string | null>) {
  return (args: string[]) => responses[args.join(" ")] ?? null;
}

test("formatBuildDatetime formats explicit timezones cleanly without 24:00 midnight rollover", () => {
  assert.equal(formatBuildDatetime("2026-12-15T04:55:12Z", "UTC"), "2026-12-15 04:55 UTC");
  assert.equal(formatBuildDatetime("2026-12-15T04:55:12Z", "America/Los_Angeles"), "2026-12-14 20:55 PST");
  assert.equal(formatBuildDatetime("2026-12-15T00:05:00Z", "UTC"), "2026-12-15 00:05 UTC");
  assert.match(formatBuildDatetime("2026-12-15T04:55:12Z", "Asia/Tokyo"), /^2026-12-15 13:55 \S+$/);
  assert.equal(formatBuildDatetime("not-a-timestamp", "UTC"), "unknown");
});

test("formatBuildDatetime defaults to local timezone matching local Date components", () => {
  const iso = "2026-12-15T04:55:12Z";
  const local = new Date(iso);
  const pad = (value: number) => String(value).padStart(2, "0");
  const expectedPrefix = `${String(local.getFullYear()).padStart(4, "0")}-${pad(local.getMonth() + 1)}-${pad(local.getDate())} ${pad(local.getHours())}:${pad(local.getMinutes())}`;
  const formatted = formatBuildDatetime(iso);
  assert.ok(
    formatted === expectedPrefix || formatted.startsWith(`${expectedPrefix} `),
    `Expected local datetime starting with "${expectedPrefix}", got "${formatted}"`
  );
});

test("formatBuildAge covers seconds, minutes, hours, days, future clock skew, and invalid inputs", () => {
  const builtAt = "2026-12-15T04:55:00.000Z";
  const builtMs = Date.parse(builtAt);

  assert.equal(formatBuildAge(builtAt, builtMs - 5 * 60_000), "just now");
  assert.equal(formatBuildAge(builtAt, builtMs), "just now");
  assert.equal(formatBuildAge(builtAt, builtMs + 59_000), "just now");
  assert.equal(formatBuildAge(builtAt, builtMs + 60_000), "1m ago");
  assert.equal(formatBuildAge(builtAt, builtMs + 4 * 60_000 + 59_000), "4m ago");
  assert.equal(formatBuildAge(builtAt, builtMs + 59 * 60_000), "59m ago");
  assert.equal(formatBuildAge(builtAt, builtMs + 60 * 60_000), "1h ago");
  assert.equal(formatBuildAge(builtAt, builtMs + (2 * 60 + 15) * 60_000), "2h 15m ago");
  assert.equal(formatBuildAge(builtAt, builtMs + 24 * 60 * 60_000), "1d ago");
  assert.equal(formatBuildAge(builtAt, builtMs + (3 * 24 + 4) * 60 * 60_000), "3d 4h ago");
  assert.equal(formatBuildAge("invalid", builtMs), "unknown");
  assert.equal(formatBuildAge(builtAt, Number.NaN), "unknown");
});

test("formatDevBuildLabel and formatDevBuildTooltip follow the branch - sha - datetime - age contract", () => {
  const info: DevBuildInfo = {
    branch: "topic/gui-dev-build-bar",
    sha: "5de7ef49f0123456789abcdef0123456789abcde",
    shortSha: "5de7ef49f",
    builtAt: "2026-12-15T04:55:00.000Z",
  };
  const nowMs = Date.parse("2026-12-15T07:10:00.000Z");

  assert.equal(
    formatDevBuildLabel(info, nowMs, "UTC"),
    "topic/gui-dev-build-bar - 5de7ef49f - 2026-12-15 04:55 UTC - 2h 15m ago"
  );
  assert.equal(
    formatDevBuildLabel(info, nowMs, "America/Los_Angeles"),
    "topic/gui-dev-build-bar - 5de7ef49f - 2026-12-14 20:55 PST - 2h 15m ago"
  );
  assert.equal(
    formatDevBuildTooltip(info),
    "topic/gui-dev-build-bar @ 5de7ef49f0123456789abcdef0123456789abcde (2026-12-15T04:55:00.000Z)"
  );
});

test("resolveDevBuildInfo disables bar on release tags and explicit disable flags", () => {
  const fullSha = "a".repeat(40);
  const taggedGit = makeGit({
    "describe --exact-match --tags HEAD": "v0.17.0",
    "rev-parse HEAD": fullSha,
    "rev-parse --short HEAD": "aaaaaaa",
    "rev-parse --abbrev-ref HEAD": "HEAD",
  });

  assert.equal(resolveDevBuildInfo({ command: "build", env: {}, runGit: taggedGit, now: fixedNow }), null);
  assert.equal(
    resolveDevBuildInfo({ command: "serve", env: { WGSE_DEV_BUILD: "0" }, runGit: taggedGit, now: fixedNow }),
    null
  );
  assert.equal(
    resolveDevBuildInfo({
      command: "build",
      env: { WGSE_RELEASE_BUILD: "1", WGSE_DEV_BUILD: "1" },
      runGit: taggedGit,
      now: fixedNow,
    }),
    null
  );
});

test("resolveDevBuildInfo populates metadata for dev builds, serve mode, explicit enable, and detached HEAD", () => {
  const fullSha = "5de7ef49f0123456789abcdef0123456789abcde";
  const devGit = makeGit({
    "rev-parse HEAD": fullSha,
    "rev-parse --short HEAD": "5de7ef49f",
    "rev-parse --abbrev-ref HEAD": "topic/gui-dev-build-bar",
  });
  assert.deepEqual(resolveDevBuildInfo({ command: "build", env: {}, runGit: devGit, now: fixedNow }), {
    branch: "topic/gui-dev-build-bar",
    sha: fullSha,
    shortSha: "5de7ef49f",
    builtAt: "2026-12-15T04:55:12.000Z",
  });

  const detachedGit = makeGit({
    "rev-parse HEAD": fullSha,
    "rev-parse --short HEAD": "5de7ef49f",
    "rev-parse --abbrev-ref HEAD": "HEAD",
  });
  assert.deepEqual(
    resolveDevBuildInfo({
      command: "build",
      env: { WGSE_DEV_BUILD: "1", WGSE_BUILD_BRANCH: "pr-preview" },
      runGit: detachedGit,
      now: fixedNow,
    }),
    {
      branch: "pr-preview",
      sha: fullSha,
      shortSha: "5de7ef49f",
      builtAt: "2026-12-15T04:55:12.000Z",
    }
  );
  assert.deepEqual(
    resolveDevBuildInfo({
      command: "build",
      env: { WGSE_DEV_BUILD: "1" },
      runGit: detachedGit,
      now: fixedNow,
    }),
    {
      branch: "detached",
      sha: fullSha,
      shortSha: "5de7ef49f",
      builtAt: "2026-12-15T04:55:12.000Z",
    }
  );

  const taggedGit = makeGit({
    "describe --exact-match --tags HEAD": "v0.17.0",
    "rev-parse HEAD": fullSha,
    "rev-parse --short HEAD": "5de7ef49f",
    "rev-parse --abbrev-ref HEAD": "HEAD",
  });
  assert.deepEqual(resolveDevBuildInfo({ command: "serve", env: {}, runGit: taggedGit, now: fixedNow }), {
    branch: "v0.17.0",
    sha: fullSha,
    shortSha: "5de7ef49f",
    builtAt: "2026-12-15T04:55:12.000Z",
  });
  assert.deepEqual(
    resolveDevBuildInfo({ command: "build", env: { WGSE_DEV_BUILD: "1" }, runGit: taggedGit, now: fixedNow }),
    {
      branch: "v0.17.0",
      sha: fullSha,
      shortSha: "5de7ef49f",
      builtAt: "2026-12-15T04:55:12.000Z",
    }
  );

  const noGit = makeGit({});
  assert.equal(resolveDevBuildInfo({ command: "build", env: {}, runGit: noGit, now: fixedNow }), null);
});

test("resolveDevBuildInfo reads real git metadata from this checkout", () => {
  const info = resolveDevBuildInfo({ command: "serve", env: {}, cwd: nextRoot, now: fixedNow });
  assert.ok(info, "Expected dev build info in a git checkout");
  assert.ok(info.branch.length > 0);
  assert.match(info.sha, /^[0-9a-f]{40}$/);
  assert.ok(info.sha.startsWith(info.shortSha));
  assert.equal(info.builtAt, "2026-12-15T04:55:12.000Z");
});
