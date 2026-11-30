import { copyFile, mkdir, readFile, writeFile } from "node:fs/promises";
import { isDesktopStringKey, parseTomlStrings } from "../dist/shared/localization.js";
import "./update-igv.mjs";
import { buildStyles } from "./web-styles.mjs";

buildStyles();

// dist is already a Tauri resource; new app documents must be included there, not left in the source tree.
const target = new URL("../dist/web/", import.meta.url);
await mkdir(target, { recursive: true });
for (const name of ["viewer.html", "viewer.css"]) {
  await copyFile(new URL(`../web/${name}`, import.meta.url), new URL(name, target));
}

const english = parseTomlStrings(await readFile(new URL("../../resources/BuiltinStrings/strings.en.toml", import.meta.url), "utf8"));
const desktop = Object.fromEntries(Object.entries(english).filter(([key]) => isDesktopStringKey(key)));
await writeFile(new URL("src/client/desktop-fallback.js", target), `export const englishDesktopStrings = ${JSON.stringify(desktop)};\n`);
