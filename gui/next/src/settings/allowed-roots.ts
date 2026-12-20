import { desktop, type AllowedFolderPick, type DesktopSettings } from "./api.ts";
import { settingsText as t } from "./strings.ts";

export type AllowedRootsPatch = Pick<
  DesktopSettings,
  "allowedRoots" | "allowedRootLabels" | "allowedRootsAccessOnly" | "rootsRestartRequired"
> & {
  rootsRestartFailed?: boolean;
};

export type AllowedRootsTarget = Pick<DesktopSettings, "path" | "target" | "allowedRoots" | "workspaceRevision">;

export type AllowedRootsChange =
  | ({ action: "add"; accessOnly?: boolean } & AllowedFolderPick)
  | { action: "remove"; folder: string }
  | { action: "apply" }
  | { action: "set_access_only"; accessOnly: boolean };

export function updateAllowedRoots(
  target: AllowedRootsTarget,
  change: AllowedRootsChange,
  signal?: AbortSignal
): Promise<AllowedRootsPatch> {
  return desktop<AllowedRootsPatch>(
    "next/settings/allowed-roots",
    {
      ...change,
      path: target.path,
      target: target.target,
      ...(change.action === "apply" || change.action === "set_access_only" ? {} : { expected: target.allowedRoots }),
    },
    signal,
    target.workspaceRevision
  );
}

export function allowedRootsError(cause: unknown): string {
  const code = cause instanceof Error ? cause.message : "";
  if (code === "invalidAllowedRoot") return t.invalidRoot;
  if (code === "allowedRootsChanged") return t.rootsChanged;
  return t.rootError;
}
