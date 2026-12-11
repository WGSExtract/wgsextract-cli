import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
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

async function bindRemoteServer(
    handleRequest: (request: IncomingMessage, response: ServerResponse) => void | Promise<void>,
    port: number,
    bindHosts: readonly string[],
    createHttpServer: (requestListener: (request: IncomingMessage, response: ServerResponse) => void) => Server,
): Promise<{ server: Server; port: number }> {
    let lastError: unknown;
    for (let index = 0; index < bindHosts.length; index += 1) {
        const host = bindHosts[index]!;
        const server = createHttpServer((request, response) => {
            markRemoteListenerRequest(request);
            void handleRequest(request, response);
        });
        try {
            const boundPort = await listenOnHost(server, host, port);
            return { server, port: boundPort };
        } catch (error) {
            await closeServer(server).catch(() => undefined);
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
