import { isIP } from "node:net";

function parseHostHeader(hostHeader) {
  if (typeof hostHeader !== "string" || hostHeader.length === 0) return null;
  if (hostHeader.startsWith("[")) {
    const match = /^\[([^\]]+)\](?::(\d{1,5}))?$/.exec(hostHeader);
    if (!match) return null;
    if (match[2] !== undefined && Number(match[2]) > 65535) return null;
    return isIP(match[1]) === 6 ? match[1].toLowerCase() : null;
  }
  const match = /^([^:\s/]+)(?::(\d{1,5}))?$/.exec(hostHeader);
  if (!match) return null;
  if (match[2] !== undefined && Number(match[2]) > 65535) return null;
  return match[1].toLowerCase();
}

export function createHostAllowlist({ bindHost = "", allowedHosts = [] } = {}) {
  const normalizedBind = bindHost
    .trim()
    .toLowerCase()
    .replace(/^\[|\]$/g, "");
  const explicitBindHost =
    normalizedBind && normalizedBind !== "0.0.0.0" && normalizedBind !== "::" && isIP(normalizedBind) === 0
      ? normalizedBind
      : null;
  const entries = [
    ...(explicitBindHost ? [explicitBindHost] : []),
    ...allowedHosts.map((entry) => entry.trim().toLowerCase()).filter(Boolean),
  ];

  return (hostHeader) => {
    const host = parseHostHeader(hostHeader);
    if (!host) return false;
    if (isIP(host) !== 0 || host === "localhost" || host.endsWith(".localhost")) return true;
    return entries.some((allowed) =>
      allowed.startsWith(".") ? host === allowed.slice(1) || host.endsWith(allowed) : host === allowed
    );
  };
}
