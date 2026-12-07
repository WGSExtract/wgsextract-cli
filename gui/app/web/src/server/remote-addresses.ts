import { execFile } from "node:child_process";
import { hostname as osHostname, networkInterfaces, type NetworkInterfaceInfo } from "node:os";
import { formatServerUrl } from "./http.js";

export type RemoteAccessUrlKind = "tailscale" | "lan" | "hostname";

export interface RemoteAccessUrl {
    url: string;
    kind: RemoteAccessUrlKind;
}

export interface DiscoveredRemoteAddresses {
    /** Exact hostnames/IPs (bracketed for IPv6) permitted in Host headers for the remote listener. */
    hostnames: string[];
    /** Prioritized URLs (without port filled in yet, represented as host+kind) to show in Settings. */
    targets: { host: string; kind: RemoteAccessUrlKind }[];
}

export interface AddressDiscoveryInput {
    interfaces: NodeJS.Dict<NetworkInterfaceInfo[]>;
    hostName: string;
    tailscaleDnsNames?: string[] | undefined;
    tailscaleIps?: string[] | undefined;
    extraAllowedHosts?: string[] | undefined;
}

const TAILSCALE_TIMEOUT_MS = 1_500;
const TAILSCALE_MAX_BUFFER = 512 * 1024;

function isTailscaleIPv4(address: string): boolean {
    const parts = address.split(".").map((part) => Number(part));
    return parts.length === 4 && parts[0] === 100 && parts[1] !== undefined && parts[1] >= 64 && parts[1] <= 127;
}

function isLinkLocalIPv4(address: string): boolean {
    return address.startsWith("169.254.");
}

function isTailscaleIPv6(address: string): boolean {
    return address.toLowerCase().startsWith("fd7a:115c:a1e0:");
}

function isLinkLocalIPv6(address: string): boolean {
    const lower = address.toLowerCase();
    return /^fe[89ab][0-9a-f]:/.test(lower);
}

function normalizeHostname(raw: string): string | undefined {
    const cleaned = raw.trim().replace(/\.+$/, "").toLowerCase();
    if (!cleaned || cleaned === "localhost" || cleaned.includes("*") || /[\s/\\]/.test(cleaned)) {
        return undefined;
    }
    return cleaned;
}

function formatHostToken(address: string): string {
    return address.includes(":") && !address.startsWith("[") ? `[${address}]` : address;
}

/**
 * Pure builder that computes the remote listener's Host allow-list and prioritized
 * display targets from local OS interfaces, hostname, Tailscale status, and config.
 */
export function buildRemoteAddresses(input: AddressDiscoveryInput): DiscoveredRemoteAddresses {
    const allowSet = new Set<string>();
    const targetSeen = new Set<string>();
    const tailscaleNames: { host: string; kind: RemoteAccessUrlKind }[] = [];
    const tailscaleIpsList: { host: string; kind: RemoteAccessUrlKind }[] = [];
    const lanIpsList: { host: string; kind: RemoteAccessUrlKind }[] = [];
    const localNamesList: { host: string; kind: RemoteAccessUrlKind }[] = [];

    const addAllowed = (host: string | undefined) => {
        if (!host) return;
        allowSet.add(host.toLowerCase());
    };
    const addTarget = (list: { host: string; kind: RemoteAccessUrlKind }[], host: string, kind: RemoteAccessUrlKind) => {
        const key = host.toLowerCase();
        if (targetSeen.has(key)) return;
        targetSeen.add(key);
        list.push({ host, kind });
    };

    for (const dnsRaw of input.tailscaleDnsNames ?? []) {
        const dns = normalizeHostname(dnsRaw);
        if (!dns) continue;
        addAllowed(dns);
        addTarget(tailscaleNames, dns, "tailscale");
        const shortName = dns.split(".", 1)[0];
        if (shortName && shortName !== dns) addAllowed(shortName);
    }

    for (const tsIpRaw of input.tailscaleIps ?? []) {
        const ip = tsIpRaw.trim();
        if (!ip) continue;
        const token = formatHostToken(ip);
        addAllowed(token);
        if (!ip.includes(":")) addTarget(tailscaleIpsList, ip, "tailscale");
    }

    for (const entries of Object.values(input.interfaces)) {
        for (const info of entries ?? []) {
            if (info.internal) continue;
            const addr = info.address.split("%", 1)[0]?.trim();
            if (!addr) continue;
            if (info.family === "IPv4") {
                if (isLinkLocalIPv4(addr)) continue;
                addAllowed(addr);
                if (isTailscaleIPv4(addr)) {
                    addTarget(tailscaleIpsList, addr, "tailscale");
                } else {
                    addTarget(lanIpsList, addr, "lan");
                }
            } else if (info.family === "IPv6") {
                if (isLinkLocalIPv6(addr)) continue;
                addAllowed(formatHostToken(addr));
                if (isTailscaleIPv6(addr)) {
                    // Only show IPv6 Tailscale URL if no IPv4/DNS Tailscale address is already listed.
                    if (tailscaleNames.length === 0 && tailscaleIpsList.length === 0) {
                        addTarget(tailscaleIpsList, addr, "tailscale");
                    }
                }
            }
        }
    }

    const host = normalizeHostname(input.hostName);
    if (host) {
        addAllowed(host);
        if (host.endsWith(".local")) {
            const shortName = host.slice(0, -".local".length);
            if (shortName) addAllowed(shortName);
            addTarget(localNamesList, host, "hostname");
        } else {
            const shortName = host.split(".", 1)[0];
            if (shortName) {
                addAllowed(shortName);
                addAllowed(`${shortName}.local`);
            }
            addTarget(localNamesList, host.includes(".") ? host : `${host}.local`, "hostname");
        }
    }

    for (const extra of input.extraAllowedHosts ?? []) {
        const trimmed = extra.trim().toLowerCase();
        if (trimmed && !trimmed.includes("*") && !/[\s/]/.test(trimmed)) {
            allowSet.add(trimmed);
        }
    }

    return {
        hostnames: [...allowSet],
        targets: [...tailscaleNames, ...tailscaleIpsList, ...lanIpsList, ...localNamesList],
    };
}

export function formatRemoteAccessUrls(
    targets: readonly { host: string; kind: RemoteAccessUrlKind }[],
    port: number,
): RemoteAccessUrl[] {
    return targets.map(({ host, kind }) => ({
        url: formatServerUrl(host, port),
        kind,
    }));
}

async function readLocalTailscaleStatus(): Promise<{ dnsNames: string[]; ips: string[] }> {
    const candidates = process.platform === "darwin"
        ? ["tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"]
        : ["tailscale"];
    for (const command of candidates) {
        const output = await runTailscaleStatus(command);
        if (!output) continue;
        try {
            const parsed = JSON.parse(output) as {
                BackendState?: unknown;
                Self?: { DNSName?: unknown; TailscaleIPs?: unknown };
            };
            if (parsed.BackendState !== undefined && parsed.BackendState !== "Running") {
                return { dnsNames: [], ips: [] };
            }
            const dnsNames = typeof parsed.Self?.DNSName === "string" ? [parsed.Self.DNSName] : [];
            const ips = Array.isArray(parsed.Self?.TailscaleIPs)
                ? parsed.Self.TailscaleIPs.filter((item): item is string => typeof item === "string")
                : [];
            return { dnsNames, ips };
        } catch {
            return { dnsNames: [], ips: [] };
        }
    }
    return { dnsNames: [], ips: [] };
}

function runTailscaleStatus(command: string): Promise<string | undefined> {
    return new Promise((resolve) => {
        execFile(
            command,
            ["status", "--json"],
            { timeout: TAILSCALE_TIMEOUT_MS, maxBuffer: TAILSCALE_MAX_BUFFER, windowsHide: true },
            (error, stdout) => {
                if (error || !stdout) resolve(undefined);
                else resolve(stdout);
            },
        );
    });
}

export async function discoverMachineRemoteAddresses(extraAllowedHosts?: string[]): Promise<DiscoveredRemoteAddresses> {
    const tailscale = await readLocalTailscaleStatus();
    return buildRemoteAddresses({
        interfaces: networkInterfaces(),
        hostName: osHostname(),
        tailscaleDnsNames: tailscale.dnsNames,
        tailscaleIps: tailscale.ips,
        extraAllowedHosts,
    });
}
