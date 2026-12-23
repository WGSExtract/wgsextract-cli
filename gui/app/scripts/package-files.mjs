// Lists the files a Windows package puts in its install folder, so that an uninstaller can later tell them from
// the user's: `wgsextractd remove-package-files` deletes only listed files with the listed contents.
import { createHash } from "node:crypto";
import { mkdir, readFile, readdir, rm, stat, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const tauriDir = fileURLToPath(new URL("../web/packagers/tauri", import.meta.url));

/** What the package's folder of lists is called, here and in the install folder (PackageFilesDir in the daemon). */
export const PACKAGE_FILES_DIR = "package-files";
export const packageFilesPath = path.join(tauriDir, "resources", PACKAGE_FILES_DIR);
export const packageFoldersPath = path.join(tauriDir, "resources", "package-folders.nsh");
/** The files of the releases before the packages had lists. */
export const earlierReleasesPath = path.join(tauriDir, "earlier-release-files.txt");

const sha256 = (contents) => createHash("sha256").update(contents).digest("hex");

/** A list's file name holds part of its own digest, so each version's stays beside the others'. */
export function packageListName(label, text) {
  return `${label}-${sha256(text).slice(0, 16)}.txt`;
}

/** The files Tauri's `bundle.resources` map installs: { path in the install folder: SHA-256 }. */
export async function packagedFiles(resources, baseDir) {
  const files = {};
  const add = async (source, destination) => {
    if (!(await stat(source)).isDirectory()) {
      files[destination] = sha256(await readFile(source));
      return;
    }
    for (const name of await readdir(source)) await add(path.join(source, name), `${destination}/${name}`);
  };
  for (const [source, destination] of Object.entries(resources)) {
    await add(path.resolve(baseDir, source), destination);
  }
  return files;
}

export function packageListText(files) {
  return Object.keys(files).sort().map((name) => `${files[name]}  ${name}\n`).join("");
}

/** Every folder of the package, each before those in it, for the uninstaller to unlink the ones that are links. */
export function packageFoldersScript(names) {
  const folders = new Set();
  for (const name of names) {
    for (let folder = path.posix.dirname(name); folder !== "."; folder = path.posix.dirname(folder)) folders.add(folder);
  }
  return [...folders].sort()
    .map((folder) => `!insertmacro UnlinkFolder "${folder.replaceAll("/", "\\")}"\n`)
    .join("");
}

/** Writes the lists and the folder script; returns the resources map with the lists added. */
export async function preparePackageFiles(resources, version) {
  await rm(packageFilesPath, { recursive: true, force: true });
  await mkdir(packageFilesPath, { recursive: true });
  const text = packageListText(await packagedFiles(resources, tauriDir));
  const earlier = (await readFile(earlierReleasesPath, "utf8")).replaceAll("\r\n", "\n");
  await writeFile(path.join(packageFilesPath, packageListName(version, text)), text);
  await writeFile(path.join(packageFilesPath, packageListName("earlier-releases", earlier)), earlier);
  const withLists = { ...resources, [`resources/${PACKAGE_FILES_DIR}`]: PACKAGE_FILES_DIR };
  await writeFile(packageFoldersPath, packageFoldersScript(Object.keys(await packagedFiles(withLists, tauriDir))));
  return withLists;
}
