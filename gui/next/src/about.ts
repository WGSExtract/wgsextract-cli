import { PROJECT_REPOSITORY_URL } from "../../app/shared/learn-doc-links.ts";
import { desktop, type DesktopSettings } from "./settings/api.ts";
import { text } from "./strings.ts";

export { PROJECT_REPOSITORY_URL };

export type AboutVersions = {
  appVersion?: string;
  appVersionDev?: boolean;
  bundleVersion?: string;
  cliVersion?: string;
};

export function aboutVersions(settings?: DesktopSettings, currentVersion?: string): AboutVersions {
  return {
    appVersion: currentVersion || settings?.appVersion,
    appVersionDev: settings?.appVersionDev,
    bundleVersion: settings?.bundleVersion,
    cliVersion: settings?.cliVersion,
  };
}

export async function refreshLocalAboutVersions(signal?: AbortSignal): Promise<AboutVersions | undefined> {
  try {
    const fresh = await desktop<DesktopSettings>("next/settings", {}, signal);
    return {
      appVersion: fresh.appVersion,
      appVersionDev: fresh.appVersionDev,
      bundleVersion: fresh.bundleVersion,
      cliVersion: fresh.cliVersion,
    };
  } catch {
    return undefined;
  }
}

export type AboutVersionRow = {
  id: "app" | "bundle" | "cli";
  label: string;
  value: string;
};

function cleanVersion(value?: string): string {
  return typeof value === "string" ? value.trim() : "";
}

export function formatAppVersion(appVersion?: string, appVersionDev?: boolean): string {
  const value = cleanVersion(appVersion);
  if (!value) return "";
  return appVersionDev ? text.aboutAppVersionDev(value) : value;
}

export function aboutVersionRows(versions: AboutVersions): AboutVersionRow[] {
  const unavailable = text.aboutVersionUnavailable;
  const app = formatAppVersion(versions.appVersion, versions.appVersionDev);
  const bundle = cleanVersion(versions.bundleVersion);
  const cli = cleanVersion(versions.cliVersion);
  return [
    { id: "app", label: text.aboutAppVersion, value: app || unavailable },
    { id: "bundle", label: text.aboutBundleVersion, value: bundle || unavailable },
    { id: "cli", label: text.aboutCliVersion, value: cli || unavailable },
  ];
}

export function formatVersionsForCopy(versions: AboutVersions): string {
  const app = cleanVersion(versions.appVersion);
  const appValue = app && versions.appVersionDev ? `${app} (dev)` : app || "unknown";
  const bundleValue = cleanVersion(versions.bundleVersion) || "unknown";
  const cliValue = cleanVersion(versions.cliVersion) || "unknown";
  return [`App version: ${appValue}`, `Bundle version: ${bundleValue}`, `CLI version: ${cliValue}`].join("\n");
}
