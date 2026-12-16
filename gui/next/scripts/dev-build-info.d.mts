import type { DevBuildInfo } from "../src/dev-build-bar.ts";

export interface ResolveDevBuildInfoOptions {
  command?: "serve" | "build" | string;
  mode?: string;
  env?: Record<string, string | undefined>;
  cwd?: string;
  runGit?: (args: string[]) => string | null;
  now?: () => Date;
}

export function resolveDevBuildInfo(options?: ResolveDevBuildInfoOptions): DevBuildInfo | null;
