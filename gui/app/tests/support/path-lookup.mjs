import { accessSync, constants, statSync } from "node:fs";
import path from "node:path";

const DIRECT_WINDOWS_EXTS = new Set([".EXE", ".COM"]);

function isExecutableFile(candidate, platform) {
  try {
    if (!statSync(candidate).isFile()) return false;
    if (platform !== "win32") accessSync(candidate, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

function windowsExtensions(command, env, directExec) {
  const existingExt = path.extname(command);
  if (existingExt) {
    if (directExec && !DIRECT_WINDOWS_EXTS.has(existingExt.toUpperCase())) {
      return [];
    }
    return [""];
  }
  const configured = (env.PATHEXT ?? ".COM;.EXE;.BAT;.CMD")
    .split(";")
    .map((ext) => ext.trim().toLowerCase())
    .filter(Boolean);
  if (!directExec) {
    return configured.length > 0 ? configured : [".com", ".exe", ".bat", ".cmd"];
  }
  const filtered = configured.filter((ext) => DIRECT_WINDOWS_EXTS.has(ext.toUpperCase()));
  return filtered.length > 0 ? filtered : [".com", ".exe"];
}

/**
 * Resolves `command` on `PATH` without spawning a subprocess. Returns an
 * absolute executable path when found, or `null` if no runnable file matches.
 * Pass `{ directExec: true }` for callers using `execFile` without a shell on
 * Windows so `.CMD`/`.BAT` shims are excluded.
 */
export function findExecutableOnPath(
  command,
  { env = process.env, directExec = false, cwd = process.cwd(), platform = process.platform } = {},
) {
  if (!command) return null;
  const hasSeparator = command.includes("/") || command.includes("\\");
  const exts = platform === "win32" ? windowsExtensions(command, env, directExec) : [""];
  if (exts.length === 0) return null;

  if (hasSeparator) {
    for (const ext of exts) {
      const candidate = path.resolve(cwd, `${command}${ext}`);
      if (isExecutableFile(candidate, platform)) return candidate;
    }
    return null;
  }

  const pathValue = env.PATH ?? env.Path;
  if (pathValue === undefined) return null;
  const delimiter = platform === "win32" ? ";" : ":";
  for (const rawDir of pathValue.split(delimiter)) {
    if (!rawDir && platform === "win32") continue;
    const dir = rawDir || cwd;
    for (const ext of exts) {
      const candidate = path.resolve(cwd, dir, `${command}${ext}`);
      if (isExecutableFile(candidate, platform)) return candidate;
    }
  }
  return null;
}
