import { execFileSync } from "node:child_process";

const RELEASE_TAG_PATTERN = /^v\d/;

function defaultRunGit(args, cwd) {
  try {
    const output = execFileSync("git", args, {
      cwd,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
    }).trim();
    return output || null;
  } catch {
    return null;
  }
}

function listHeadTags(runGit) {
  const output = runGit(["tag", "--points-at", "HEAD"]);
  if (!output) return [];
  return output
    .split(/\r?\n/)
    .map((tag) => tag.trim())
    .filter(Boolean);
}

export function resolveDevBuildInfo({
  command = "build",
  mode = "production",
  env = process.env,
  cwd = process.cwd(),
  runGit = (args) => defaultRunGit(args, cwd),
  now = () => new Date(),
} = {}) {
  void mode;
  if (env.WGSE_DEV_BUILD === "0" || env.WGSE_RELEASE_BUILD === "1") {
    return null;
  }

  const headTags = listHeadTags(runGit);
  const hasReleaseTag = headTags.some((tag) => RELEASE_TAG_PATTERN.test(tag));

  if (command === "build" && hasReleaseTag) {
    return null;
  }

  const explicitEnable = env.WGSE_DEV_BUILD === "1";
  const sha = runGit(["rev-parse", "HEAD"]);
  if (!sha && !explicitEnable) {
    return null;
  }

  const resolvedSha = sha ?? "unknown";
  const shortSha = (sha ? runGit(["rev-parse", "--short", "HEAD"]) : null) ?? resolvedSha.slice(0, 7);

  const envBranch = env.WGSE_BUILD_BRANCH?.trim();
  let branch = envBranch || runGit(["rev-parse", "--abbrev-ref", "HEAD"]);
  if (!branch || branch === "HEAD") {
    branch = headTags[0] || "detached";
  }

  const builtAt = now().toISOString();
  const rawCommitTime = sha ? runGit(["show", "-s", "--format=%cI", "HEAD"]) : null;
  const commitTime = rawCommitTime && Number.isFinite(Date.parse(rawCommitTime)) ? rawCommitTime : builtAt;

  return {
    branch,
    sha: resolvedSha,
    shortSha,
    commitTime,
    deployTime: builtAt,
    builtAt,
  };
}
