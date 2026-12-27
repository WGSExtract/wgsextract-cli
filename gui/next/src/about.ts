import { PROJECT_REPOSITORY_URL } from "../../app/shared/learn-doc-links.ts";
import { desktop, type DesktopSettings } from "./settings/api.ts";
import { text } from "./strings.ts";

export { PROJECT_REPOSITORY_URL };

export type AboutVersions = {
  appVersion?: string;
  appVersionDev?: boolean;
  bundleVersion?: string;
  daemonVersion?: string;
  cliVersion?: string;
  hostName?: string;
};

function localShellVersion(): string | undefined {
  if (typeof window !== "undefined") {
    const version = (window as Window & { WGSEXTRACT_GUI_APPLICATION_VERSION?: string })
      .WGSEXTRACT_GUI_APPLICATION_VERSION;
    if (version?.trim()) return version;
  }
  if (typeof __WGSE_DEV_BUILD__ !== "undefined" && __WGSE_DEV_BUILD__) return __WGSE_DEV_BUILD__.shortSha;
  return undefined;
}

export function aboutVersions(settings?: DesktopSettings, currentVersion?: string): AboutVersions {
  const appVersion = cleanVersion(currentVersion) || cleanVersion(settings?.appVersion) || localShellVersion();
  return {
    appVersion,
    appVersionDev:
      settings?.appVersionDev ??
      (!cleanVersion(currentVersion) &&
        !cleanVersion(settings?.appVersion) &&
        typeof __WGSE_DEV_BUILD__ !== "undefined" &&
        !!__WGSE_DEV_BUILD__ &&
        appVersion === __WGSE_DEV_BUILD__.shortSha),
    bundleVersion: settings?.bundleVersion,
    daemonVersion: settings?.daemonVersion,
    cliVersion: settings?.cliVersion,
    hostName: settings?.hostName,
  };
}

export async function refreshLocalAboutVersions(signal?: AbortSignal): Promise<AboutVersions | undefined> {
  try {
    const fresh = await desktop<DesktopSettings>("next/settings", {}, signal);
    return aboutVersions(fresh);
  } catch {
    return undefined;
  }
}

export type AboutVersionRow = {
  id: "app" | "daemon" | "cli";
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

export function aboutProductVersion(versions: AboutVersions): string {
  const version =
    cleanVersion(versions.bundleVersion) ||
    formatAppVersion(versions.appVersion, versions.appVersionDev) ||
    cleanVersion(versions.cliVersion);
  return version ? `WGS Extract ${version}` : "WGS Extract";
}

export function aboutVersionRows(versions: AboutVersions): AboutVersionRow[] {
  return [
    {
      id: "app" as const,
      label: text.aboutAppVersion,
      value: formatAppVersion(versions.appVersion, versions.appVersionDev),
    },
    { id: "daemon" as const, label: text.aboutDaemonVersion, value: cleanVersion(versions.daemonVersion) },
    { id: "cli" as const, label: text.aboutCliVersion, value: cleanVersion(versions.cliVersion) },
  ].filter(({ value }) => !!value);
}

/* eslint-disable wgse/no-hardcoded-copy -- Copied details go into support requests, so they stay in English. */
export function formatVersionsForCopy(versions: AboutVersions): string {
  const app = cleanVersion(versions.appVersion);
  const appWithDev = app && `${app}${versions.appVersionDev ? " (dev)" : ""}`;
  const productVersion = cleanVersion(versions.bundleVersion) || appWithDev || cleanVersion(versions.cliVersion);
  const lines = [productVersion ? `WGS Extract ${productVersion}` : "WGS Extract"];
  if (app) lines.push(`Desktop app: ${app}${versions.appVersionDev ? " (dev)" : ""}`);
  const daemon = cleanVersion(versions.daemonVersion);
  if (daemon) lines.push(`Background service: ${daemon}`);
  const cli = cleanVersion(versions.cliVersion);
  if (cli) lines.push(`Command line: ${cli}`);
  if (versions.hostName?.trim()) lines.push(`Computer name: ${versions.hostName.trim()}`);
  return lines.join("\n");
}
/* eslint-enable wgse/no-hardcoded-copy */
