import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

export function appSupportDirectoryFor(home, appDataName = "verification", platform = process.platform) {
    if (platform === "darwin") {
        return path.join(home, "Library", "Application Support", appDataName);
    }
    if (platform === "win32") {
        return path.join(home, appDataName);
    }
    return path.join(home, appDataName);
}

export async function configureOfflineVerification(output) {
    const home = path.join(output, "home");
    const appDataName = "verification";
    Object.assign(process.env, {
        HOME: home, USERPROFILE: home, LOCALAPPDATA: home, XDG_DATA_HOME: home,
        WGSEXTRACT_GUI_APP_DATA_NAME: appDataName,
    });
    const appSupportDir = appSupportDirectoryFor(home, appDataName);
    const settingsFile = path.join(appSupportDir, "settings.json");
    await mkdir(appSupportDir, { recursive: true });
    await writeFile(settingsFile, '{"networkConsent":"deferred"}\n');
    return { home, appSupportDir, settingsFile };
}
