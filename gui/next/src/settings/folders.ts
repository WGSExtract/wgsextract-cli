export const workFolders = ["output_directory", "temp_directory"] as const;
export const additionalFolders = [
  "mygenomes_library",
  "reference_library",
  "reference_genome_library",
  "log_dir",
] as const;
export const folderSettings = [...workFolders, ...additionalFolders] as const;

export type FolderSetting = (typeof folderSettings)[number];
export type StoragePlacement = "cloud" | "network" | null;
export type FolderStorage = {
  bytes?: Partial<Record<FolderSetting | "workspace", number>>;
  placement?: Partial<Record<FolderSetting | "workspace", StoragePlacement>>;
};

export function folderCanReset(key: FolderSetting) {
  return key === "output_directory" || key === "temp_directory";
}

export function samePickedFolder(picked: string, current: string, workspace: string, bundle: string) {
  const windows = /^(?:[a-z]:|\\\\)/i.test(workspace);
  const clean = (value: string) => (windows ? value.toLowerCase().replaceAll("\\", "/") : value).replace(/\/+$/, "");
  const expanded = current
    .replace(/^\{\{usersWorkspace\}\}(?=[\\/]|$)/, () => workspace)
    .replace(/^\{\{bundleWorkspace\}\}(?=[\\/]|$)/, () => bundle);
  // The native picker may spell the same directory with a trailing separator.
  return !!current && clean(picked) === clean(expanded);
}
