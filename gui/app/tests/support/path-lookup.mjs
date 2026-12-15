import { accessSync, constants, statSync } from "node:fs";
import path from "node:path";

function isExecutableFile(candidate) {
  try {
    if (!statSync(candidate).isFile()) return false;
    if (process.platform !== "win32") accessSync(candidate, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

/**
 * Resolves `command` on `PATH` without spawning a subprocess. Returns the
 * executable path when found, or `null` if no runnable file matches.
 */
export function findExecutableOnPath(command, env = process.env) {
  if (!command) return null;
  const hasSeparator = command.includes("/") || command.includes("\\");
  const windowsExts = process.platform === "win32" && !path.extname(command)
    ? (env.PATHEXT ?? ".COM;.EXE;.BAT;.CMD").split(";").filter(Boolean)
    : [""];
  if (hasSeparator) {
    for (const ext of windowsExts) {
      const candidate = `${command}${ext}`;
      if (isExecutableFile(candidate)) return candidate;
    }
    return null;
  }
  const pathValue = env.PATH ?? env.Path ?? "";
  for (const dir of pathValue.split(path.delimiter)) {
    if (!dir) continue;
    for (const ext of windowsExts) {
      const candidate = path.join(dir, `${command}${ext}`);
      if (isExecutableFile(candidate)) return candidate;
    }
  }
  return null;
}
