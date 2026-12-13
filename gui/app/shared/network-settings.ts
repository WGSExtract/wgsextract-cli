import {
    defaultPolicy,
    type PolicyDesktopConsentState,
    type PolicyNetworkMode,
} from "./policy.js";

const networkModesPolicy = defaultPolicy().network_links.network_modes;

export const orderedNetworkModes: readonly PolicyNetworkMode[] = networkModesPolicy.ordered_modes;
export const networkModes: readonly PolicyNetworkMode[] = [...orderedNetworkModes].reverse();
export const networkPreferences: readonly ("automatic" | PolicyNetworkMode)[] = ["automatic", ...networkModes];
export type NetworkMode = PolicyNetworkMode;
export type NetworkPreference = "automatic" | NetworkMode;
export type NetworkCost = "constrained" | "unconstrained" | "unknown";
export const defaultDesktopConsent: PolicyDesktopConsentState = networkModesPolicy.default_desktop_consent;
export const pendingEffectiveNetworkMode: PolicyNetworkMode = networkModesPolicy.pending_effective_mode;

const networkModeRankMap: ReadonlyMap<NetworkMode, number> = new Map(
    orderedNetworkModes.map((mode, rank) => [mode, rank]),
);

export function networkModeRank(mode: NetworkMode): number {
    return networkModeRankMap.get(mode) ?? 0;
}

export function moreRestrictiveNetworkMode(first: NetworkMode, second: NetworkMode): NetworkMode {
    return networkModeRank(first) <= networkModeRank(second) ? first : second;
}

export type NetworkSettings = {
    /** The first-launch answer. "deferred" (Not now) holds back automatic setup until the user runs setup. */
    consent: PolicyDesktopConsentState;
    /** Allow check for updates: at launch and when setup runs. On by default; Not now turns it off. */
    allowUpdateChecks: boolean;
    mode: NetworkPreference;
    detectedCost: NetworkCost;
};

export function effectiveNetworkMode(settings: NetworkSettings): NetworkMode {
    if (settings.consent === defaultDesktopConsent) return pendingEffectiveNetworkMode;
    if (settings.mode !== "automatic") return settings.mode;
    return settings.detectedCost === "unconstrained" ? "full" : "low";
}

/** Network mode Off is the one switch for all network activity; Allow check for updates turns off only those. */
export function networkAllowed(settings: NetworkSettings, activity: "explicit" | "external" | "startup-setup" | "startup-update" | "startup-download") {
    if (settings.consent === defaultDesktopConsent) return false;
    if (activity === "explicit") return true;
    const mode = effectiveNetworkMode(settings);
    if (mode === "off") return false;
    if (activity === "external") return true;
    if (activity === "startup-setup") return settings.consent === "accepted" && mode === "full";
    // Low allows the small update check, not the automatic download.
    return settings.allowUpdateChecks && (mode === "full" || activity === "startup-update");
}
