import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import { createConnection, createServer as createNetServer, Server as NetServer, type Socket } from "node:net";
import { errnoCode, errorMessage, HttpError } from "./errors.js";
import {
    discoverMachineRemoteAddresses,
    formatRemoteAccessUrls,
    type DiscoveredRemoteAddresses,
    type RemoteAccessUrl,
} from "./remote-addresses.js";
import { markRemoteListenerRequest } from "./request-guard.js";

const AUTO_PORT_SEARCH_LIMIT = 32;
const ADDRESS_REFRESH_TTL_MS = 10_000;
const LOOPBACK_CONNECT_TIMEOUT_MS = 1_500;
const LOOPBACK_VERIFY_TIMEOUT_MS = 250;

export interface RemoteListenerStatus {
    listening: boolean;
    port?: number;
    urls: RemoteAccessUrl[];
    error?: string;
}

export interface RemoteListenerSyncOptions {
    enabled: boolean;
    configuredPort?: number | undefined;
    extraAllowedHosts?: string[] | undefined;
}

export interface RemoteListener {
    sync(options: RemoteListenerSyncOptions): Promise<RemoteListenerStatus>;
    status(extraAllowedHosts?: string[]): Promise<RemoteListenerStatus>;
    allowedHostnames(): string[];
    stop(): Promise<void>;
}

export interface CreateRemoteListenerOptions {
    getDesktopPort: () => number;
    handleRequest: (request: IncomingMessage, response: ServerResponse) => void | Promise<void>;
    discoverAddresses?: (extraAllowedHosts?: string[]) => Promise<DiscoveredRemoteAddresses>;
    /** Override bind hosts for tests; defaults to dual-stack "::" with fallback to "0.0.0.0". */
    bindHosts?: string[];
    /** Override HTTP server factory for tests; defaults to node:http createServer. */
    createHttpServer?: (requestListener: (request: IncomingMessage, response: ServerResponse) => void) => Server;
    now?: () => number;
}

function listenOnHost(server: Server, host: string, port: number): Promise<number> {
    return new Promise((resolve, reject) => {
        const onError = (error: Error) => {
            server.off("listening", onListening);
            reject(error);
        };
        const onListening = () => {
            server.off("error", onError);
            const addr = server.address();
            resolve(typeof addr === "object" && addr ? addr.port : port);
        };
        server.once("error", onError);
        server.once("listening", onListening);
        if (host === "::") {
            server.listen({ host, port, ipv6Only: false });
        } else {
            server.listen({ host, port });
        }
    });
}

function closeServer(server: Server): Promise<void> {
    server.closeAllConnections();
    return new Promise((resolve) => {
        server.close(() => resolve());
    });
}

function isWildcardBindHost(host: string): boolean {
    return host === "::" || host === "0.0.0.0";
}

function loopbackHostsForWildcard(host: string): readonly ("127.0.0.1" | "::1")[] {
    return host === "::" ? ["127.0.0.1", "::1"] : ["127.0.0.1"];
}

function isLoopbackAddress(address: string | undefined): boolean {
    if (!address) return false;
    const normalized = address.replace(/^::ffff:/i, "");
    return normalized === "127.0.0.1" || normalized === "::1";
}

function isUnavailableAddressError(code: string | undefined): boolean {
    return code === "EAFNOSUPPORT" || code === "EADDRNOTAVAIL" || code === "ENETUNREACH" || code === "EHOSTUNREACH";
}

function makeErrnoError(code: string, message: string): NodeJS.ErrnoException {
    const error = new Error(message) as NodeJS.ErrnoException;
    error.code = code;
    return error;
}

async function assertLoopbackPortAvailable(probeHost: "127.0.0.1" | "::1", port: number): Promise<void> {
    const probe = createNetServer();
    try {
        await new Promise<void>((resolve, reject) => {
            const onError = (error: Error) => {
                probe.off("listening", onListening);
                reject(error);
            };
            const onListening = () => {
                probe.off("error", onError);
                resolve();
            };
            probe.once("error", onError);
            probe.once("listening", onListening);
            probe.listen({ host: probeHost, port });
        });
    } catch (error) {
        if (isUnavailableAddressError(errnoCode(error))) {
            return;
        }
        throw error;
    } finally {
        await new Promise<void>((resolve) => {
            if (!probe.listening) {
                resolve();
                return;
            }
            probe.close(() => resolve());
        });
    }
}

function verifyLoopbackOwnership(
    server: Server,
    probeHost: "127.0.0.1" | "::1",
    port: number,
): Promise<"owned" | "shadowed" | "refused" | "unavailable"> {
    return new Promise((resolve) => {
        let settled = false;
        let clientConnected = false;
        let clientLocalPort: number | undefined;
        const acceptedPorts = new Set<number>();
        let client: Socket | undefined;
        let timer: ReturnType<typeof setTimeout> | undefined;

        const finish = (outcome: "owned" | "shadowed" | "refused" | "unavailable") => {
            if (settled) return;
            settled = true;
            if (timer) clearTimeout(timer);
            server.off("connection", onConnection);
            if (client) {
                client.removeAllListeners();
                client.on("error", () => undefined);
                client.destroy();
            }
            resolve(outcome);
        };

        const checkMatch = () => {
            if (clientLocalPort !== undefined && acceptedPorts.has(clientLocalPort)) {
                finish("owned");
            }
        };

        const onConnection = (socket: Socket) => {
            if (socket.remotePort !== undefined && isLoopbackAddress(socket.remoteAddress)) {
                acceptedPorts.add(socket.remotePort);
                if (client?.localPort !== undefined) {
                    clientLocalPort = client.localPort;
                }
                checkMatch();
            }
        };

        server.on("connection", onConnection);
        timer = setTimeout(() => finish("unavailable"), LOOPBACK_CONNECT_TIMEOUT_MS);
        timer.unref?.();

        client = createConnection({ host: probeHost, port });
        client.once("connect", () => {
            clientConnected = true;
            clientLocalPort = client?.localPort;
            checkMatch();
            if (!settled) {
                if (timer) clearTimeout(timer);
                timer = setTimeout(() => finish("shadowed"), LOOPBACK_VERIFY_TIMEOUT_MS);
                timer.unref?.();
            }
        });
        client.once("data", () => {
            finish("shadowed");
        });
        client.once("error", (error) => {
            if (clientConnected) {
                checkMatch();
                return;
            }
            if (errnoCode(error) === "ECONNREFUSED") {
                finish("refused");
                return;
            }
            finish("unavailable");
        });
    });
}

async function bindRemoteServer(
    handleRequest: (request: IncomingMessage, response: ServerResponse) => void | Promise<void>,
    port: number,
    bindHosts: readonly string[],
    createHttpServer: (requestListener: (request: IncomingMessage, response: ServerResponse) => void) => Server,
): Promise<{ server: Server; port: number }> {
    let lastError: unknown;
    for (let index = 0; index < bindHosts.length; index += 1) {
        const host = bindHosts[index]!;
        const isWildcard = isWildcardBindHost(host);
        const loopbackHosts = isWildcard ? loopbackHostsForWildcard(host) : [];
        let server: Server | undefined;
        try {
            // On Windows (Winsock without SO_EXCLUSIVEADDRUSE) and BSD/macOS, binding a wildcard
            // address (:: or 0.0.0.0) succeeds even when another process already holds 127.0.0.1:port
            // or [::1]:port, leaving loopback traffic routed to that other process (#2663).
            if (isWildcard && port > 0) {
                for (const probeHost of loopbackHosts) {
                    await assertLoopbackPortAvailable(probeHost, port);
                }
            }
            server = createHttpServer((request, response) => {
                markRemoteListenerRequest(request);
                void handleRequest(request, response);
            });
            const boundPort = await listenOnHost(server, host, port);
            if (isWildcard && server instanceof NetServer && server.listening) {
                for (const probeHost of loopbackHosts) {
                    const outcome = await verifyLoopbackOwnership(server, probeHost, boundPort);
                    if (outcome === "shadowed") {
                        throw makeErrnoError(
                            "EADDRINUSE",
                            `listen EADDRINUSE: loopback address ${probeHost}:${boundPort} is owned by another listener`,
                        );
                    }
                    if (outcome === "refused" && host === "::" && probeHost === "127.0.0.1" && index + 1 < bindHosts.length) {
                        throw makeErrnoError(
                            "EAFNOSUPPORT",
                            `Dual-stack :: listener on port ${boundPort} did not accept IPv4 loopback connections`,
                        );
                    }
                }
            }
            return { server, port: boundPort };
        } catch (error) {
            if (server) await closeServer(server).catch(() => undefined);
            lastError = error;
            const code = errnoCode(error);
            const canFallback = index + 1 < bindHosts.length && (code === "EAFNOSUPPORT" || code === "EADDRNOTAVAIL");
            if (!canFallback) throw error;
        }
    }
    throw lastError ?? new Error("Could not bind remote access listener.");
}

async function bindFirstAvailablePort(
    handleRequest: (request: IncomingMessage, response: ServerResponse) => void | Promise<void>,
    desktopPort: number,
    bindHosts: readonly string[],
    createHttpServer: (requestListener: (request: IncomingMessage, response: ServerResponse) => void) => Server,
): Promise<{ server: Server; port: number }> {
    const candidates: number[] = [];
    if (desktopPort > 0) {
        for (let offset = 1; offset <= AUTO_PORT_SEARCH_LIMIT; offset += 1) {
            const candidate = desktopPort + offset;
            if (candidate <= 65535) candidates.push(candidate);
        }
    }
    candidates.push(0);
    let lastError: unknown;
    for (const candidate of candidates) {
        try {
            return await bindRemoteServer(handleRequest, candidate, bindHosts, createHttpServer);
        } catch (error) {
            lastError = error;
            const code = errnoCode(error);
            if (candidate !== 0 && (code === "EADDRINUSE" || code === "EACCES")) {
                continue;
            }
            throw error;
        }
    }
    throw lastError ?? new Error("Could not find a free port for remote access.");
}

export function createRemoteListener(options: CreateRemoteListenerOptions): RemoteListener {
    const discover = options.discoverAddresses ?? discoverMachineRemoteAddresses;
    const bindHosts = options.bindHosts ?? ["::", "0.0.0.0"];
    const createHttpServer = options.createHttpServer ?? createServer;
    const now = options.now ?? (() => Date.now());

    let activeServer: Server | undefined;
    let boundPort: number | undefined;
    let discovered: DiscoveredRemoteAddresses = { hostnames: [], targets: [] };
    let discoveredAt = 0;
    let lastExtraAllowedHosts: string[] | undefined;
    let lastError: string | undefined;
    let opChain: Promise<unknown> = Promise.resolve();

    function enqueue<T>(work: () => Promise<T>): Promise<T> {
        const next = opChain.then(work, work);
        opChain = next.catch(() => undefined);
        return next;
    }

    async function refreshAddresses(extraAllowedHosts?: string[], force = false): Promise<void> {
        const sameExtras = JSON.stringify(extraAllowedHosts ?? []) === JSON.stringify(lastExtraAllowedHosts ?? []);
        if (!force && sameExtras && discoveredAt > 0 && now() - discoveredAt < ADDRESS_REFRESH_TTL_MS) {
            return;
        }
        discovered = await discover(extraAllowedHosts);
        lastExtraAllowedHosts = extraAllowedHosts ? [...extraAllowedHosts] : undefined;
        discoveredAt = now();
    }

    async function stopActive(): Promise<void> {
        const previous = activeServer;
        activeServer = undefined;
        boundPort = undefined;
        discovered = { hostnames: [], targets: [] };
        discoveredAt = 0;
        lastExtraAllowedHosts = undefined;
        if (previous) {
            await closeServer(previous);
        }
    }

    function currentStatus(): RemoteListenerStatus {
        if (activeServer && boundPort !== undefined) {
            return {
                listening: true,
                port: boundPort,
                urls: formatRemoteAccessUrls(discovered.targets, boundPort),
            };
        }
        return {
            listening: false,
            urls: [],
            ...(lastError ? { error: lastError } : {}),
        };
    }

    return {
        sync(syncOptions) {
            return enqueue(async () => {
                if (!syncOptions.enabled) {
                    lastError = undefined;
                    await stopActive();
                    return currentStatus();
                }
                const desktopPort = options.getDesktopPort();
                const configuredPort = syncOptions.configuredPort;
                if (configuredPort !== undefined && configuredPort === desktopPort) {
                    const message = `Configured server.remote_port (${configuredPort}) matches the desktop port.`;
                    lastError = message;
                    throw new HttpError(409, message, "remote_port_conflict");
                }
                await refreshAddresses(syncOptions.extraAllowedHosts, true);
                const alreadyMatching = activeServer !== undefined && boundPort !== undefined
                    && boundPort !== desktopPort
                    && (configuredPort === undefined || boundPort === configuredPort);
                if (!alreadyMatching) {
                    const previous = activeServer;
                    activeServer = undefined;
                    boundPort = undefined;
                    if (previous) await closeServer(previous);
                    try {
                        const bound = configuredPort !== undefined
                            ? await bindRemoteServer(options.handleRequest, configuredPort, bindHosts, createHttpServer)
                            : await bindFirstAvailablePort(options.handleRequest, desktopPort, bindHosts, createHttpServer);
                        activeServer = bound.server;
                        boundPort = bound.port;
                        lastError = undefined;
                    } catch (error) {
                        const detail = errorMessage(error);
                        lastError = detail;
                        throw new HttpError(
                            409,
                            `Could not start remote access listener: ${detail}`,
                            "remote_listener_failed",
                        );
                    }
                }
                return currentStatus();
            });
        },
        status(extraAllowedHosts) {
            return enqueue(async () => {
                if (activeServer && boundPort !== undefined) {
                    await refreshAddresses(extraAllowedHosts ?? lastExtraAllowedHosts, false);
                }
                return currentStatus();
            });
        },
        allowedHostnames() {
            return discovered.hostnames;
        },
        stop() {
            return enqueue(async () => {
                lastError = undefined;
                await stopActive();
            });
        },
    };
}
