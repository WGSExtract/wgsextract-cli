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

  const explicitEnable = env.WGSE_DEV_BUILD === "1";
  const exactTag = runGit(["describe", "--exact-match", "--tags", "HEAD"]);

  if (!explicitEnable && command === "build" && exactTag && RELEASE_TAG_PATTERN.test(exactTag)) {
    return null;
  }

  const sha = runGit(["rev-parse", "HEAD"]);
  if (!sha && !explicitEnable) {
    return null;
  }

  const resolvedSha = sha ?? "unknown";
  const shortSha = (sha ? runGit(["rev-parse", "--short", "HEAD"]) : null) ?? resolvedSha.slice(0, 7);

  const envBranch = env.WGSE_BUILD_BRANCH?.trim();
  let branch = envBranch || runGit(["rev-parse", "--abbrev-ref", "HEAD"]);
  if (!branch || branch === "HEAD") {
    branch = exactTag || "detached";
  }

  return {
    branch,
    sha: resolvedSha,
    shortSha,
    builtAt: now().toISOString(),
  };
}
