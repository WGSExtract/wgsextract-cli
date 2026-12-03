import path from "node:path";
import { HttpError } from "./errors.js";
import { fileInfo } from "./http.js";
import type { RequestHandlerContext } from "./routes/context.js";
import { readAppSettings, updateAppSettings } from "./workspace-location.js";

export type AppUI = "classic" | "next";

export async function canUseNextUI({ distRoot, manifest }: Pick<RequestHandlerContext, "distRoot" | "manifest">) {
    return manifest?.id === "wgs-extract" && distRoot
        ? (await fileInfo(path.join(distRoot, "next", "index.html")))?.isFile() === true
        : false;
}

export function parseAppUI(value: unknown): AppUI {
    if (value === "classic" || value === "next") return value;
    throw new HttpError(400, "Expected 'classic' or 'next' for ui.");
}

export async function savedAppUI(): Promise<AppUI> {
    return (await readAppSettings()).ui === "next" ? "next" : "classic";
}

export async function saveAppUI(ui: AppUI) {
    await updateAppSettings((settings) => ({ ...settings, ui }));
    return { ui };
}
