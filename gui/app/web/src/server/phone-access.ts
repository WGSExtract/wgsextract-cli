import { randomBytes } from "node:crypto";
import type { IncomingMessage } from "node:http";
import { HttpError } from "./errors.js";
import { tokenMatches } from "./token-comparison.js";

export const phoneTokenHeader = "x-wgse-phone-token";
export const phoneCookieName = "wgse_phone";
export const defaultPhoneSessionLifetimeMs = 7 * 24 * 60 * 60 * 1000;

export interface PhoneAccessPermissions {
    viewResults: boolean;
    downloadResults: boolean;
}

export interface PhoneAccessSession {
    readonly id: string;
    readonly label: string;
    readonly createdAt: number;
    readonly expiresAt: number;
    readonly lastSeenAt: number;
    readonly revokedAt?: number;
    readonly permissions: Readonly<PhoneAccessPermissions>;
}

export type PhoneAuthFailureReason = "unpaired" | "expired" | "revoked";

export type PhoneAuthResult =
    | { ok: true; session: PhoneAccessSession; secret: string }
    | { ok: false; reason: PhoneAuthFailureReason };

export interface PairPhoneOptions {
    label: string;
    permissions?: Partial<PhoneAccessPermissions>;
    lifetimeMs?: number;
}

interface StoredPhoneSession {
    id: string;
    secret: string;
    label: string;
    createdAt: number;
    expiresAt: number;
    lastSeenAt: number;
    revokedAt?: number;
    permissions: PhoneAccessPermissions;
}

interface AttachedPhoneAuth {
    session: PhoneAccessSession;
    secret: string;
}

const phoneTokenPattern = /^([A-Za-z0-9_-]{32})\.([A-Za-z0-9_-]{43})$/;
const phoneJobReadPattern = /^\/api\/next\/jobs(?:\/[A-Za-z0-9-]+(?:\/(?:events|outputs|relatedness|report|variants))?)?$/;
const phoneFilePattern = /^\/api\/next\/files\/(?:jobs\/[A-Za-z0-9-]+\/[A-Za-z0-9_-]{43}|library\/[a-f0-9]{64})\/(view|download)$/;
const attachedPhoneSessions = new WeakMap<IncomingMessage, AttachedPhoneAuth>();

function snapshot(entry: StoredPhoneSession): PhoneAccessSession {
    return {
        id: entry.id,
        label: entry.label,
        createdAt: entry.createdAt,
        expiresAt: entry.expiresAt,
        lastSeenAt: entry.lastSeenAt,
        ...(entry.revokedAt === undefined ? {} : { revokedAt: entry.revokedAt }),
        permissions: { ...entry.permissions },
    };
}

export function isEncryptedRequest(request: IncomingMessage | undefined): boolean {
    return Boolean(request && "encrypted" in request.socket && (request.socket as { encrypted?: boolean }).encrypted);
}

/**
 * Returns the value of a single named cookie, undefined if absent, or null if duplicated.
 * Rejecting duplicated cookies prevents cookie-shadowing ambiguity.
 */
export function extractCookieValue(request: IncomingMessage, name: string): string | undefined | null {
    const header = request.headers.cookie;
    if (!header) return undefined;
    const prefix = `${name}=`;
    const matches = header.split(/;\s*/).filter((part) => part.startsWith(prefix));
    if (matches.length === 0) return undefined;
    if (matches.length > 1) return null;
    return matches[0]?.slice(prefix.length);
}

export function extractPhoneToken(request: IncomingMessage): {
    token?: string;
    source?: "header" | "cookie";
    invalid?: boolean;
} {
    const header = request.headers[phoneTokenHeader];
    if (header !== undefined) {
        if (typeof header !== "string" || !header.trim()) return { source: "header", invalid: true };
        return { token: header.trim(), source: "header" };
    }
    const cookie = extractCookieValue(request, phoneCookieName);
    if (cookie === null) return { source: "cookie", invalid: true };
    if (cookie !== undefined) return { token: cookie, source: "cookie" };
    return {};
}

export function attachPhoneSession(request: IncomingMessage, session: PhoneAccessSession, secret: string) {
    attachedPhoneSessions.set(request, { session, secret });
}

export function phoneSessionFor(request: IncomingMessage): PhoneAccessSession | undefined {
    return attachedPhoneSessions.get(request)?.session;
}

export function phoneSecretFor(request: IncomingMessage): string | undefined {
    return attachedPhoneSessions.get(request)?.secret;
}

export function isPhoneSessionRequest(request: IncomingMessage): boolean {
    return attachedPhoneSessions.has(request);
}

export function phoneAuthError(reason: PhoneAuthFailureReason): HttpError {
    if (reason === "expired") {
        return new HttpError(401, "This phone pairing has expired. Pair this device again on the computer.", "phone_session_expired");
    }
    if (reason === "revoked") {
        return new HttpError(401, "This phone pairing was revoked. Pair this device again on the computer.", "phone_session_revoked");
    }
    return new HttpError(401, "Phone access requires an active paired device.", "phone_session_unauthorized");
}

export function phonePermissionError(action: "view" | "download"): HttpError {
    const verb = action === "view" ? "viewing" : "downloading";
    return new HttpError(403, `This phone pairing does not allow ${verb} results.`, "phone_permission_denied");
}

export function phoneCookieHeader(token: string, maxAgeSeconds: number, request?: IncomingMessage): string {
    const secure = isEncryptedRequest(request) ? "; Secure" : "";
    return `${phoneCookieName}=${token}; Path=/; Max-Age=${Math.max(0, Math.floor(maxAgeSeconds))}; HttpOnly; SameSite=Strict${secure}`;
}

export function isAllowedPhoneRoute(method: string, pathname: string): boolean {
    if ((method === "GET" || method === "HEAD") && pathname === "/api/next/library") return true;
    if (method === "POST" && pathname === "/api/next/settings") return true;
    if (method === "GET" && phoneJobReadPattern.test(pathname)) return true;
    if ((method === "POST" || method === "GET" || method === "HEAD") && phoneFilePattern.test(pathname)) return true;
    return false;
}

export class PhoneAccessStore {
    private readonly sessions = new Map<string, StoredPhoneSession>();
    private readonly clock: () => number;
    private readonly maxSessions: number;

    constructor(options: { now?: () => number; maxSessions?: number } = {}) {
        this.clock = options.now ?? Date.now;
        this.maxSessions = options.maxSessions ?? 64;
    }

    currentTime(): number {
        return this.clock();
    }

    pair(options: PairPhoneOptions): { session: PhoneAccessSession; token: string } {
        const label = options.label.trim().slice(0, 80);
        if (!label) throw new HttpError(400, "A paired device needs a name.");
        const lifetimeMs = options.lifetimeMs ?? defaultPhoneSessionLifetimeMs;
        if (!Number.isFinite(lifetimeMs) || lifetimeMs <= 0) {
            throw new HttpError(400, "Pairing lifetime must be positive.");
        }
        const now = this.clock();
        const id = randomBytes(24).toString("base64url");
        const secret = randomBytes(32).toString("base64url");
        const entry: StoredPhoneSession = {
            id,
            secret,
            label,
            createdAt: now,
            expiresAt: now + lifetimeMs,
            lastSeenAt: now,
            permissions: {
                viewResults: options.permissions?.viewResults ?? true,
                downloadResults: options.permissions?.downloadResults ?? true,
            },
        };
        this.evictIfFull(now);
        this.sessions.set(id, entry);
        return { session: snapshot(entry), token: `${id}.${secret}` };
    }

    revoke(id: string): boolean {
        const entry = this.sessions.get(id);
        if (!entry) return false;
        if (entry.revokedAt === undefined) entry.revokedAt = this.clock();
        return true;
    }

    revokeAll() {
        const now = this.clock();
        for (const entry of this.sessions.values()) {
            if (entry.revokedAt === undefined) entry.revokedAt = now;
        }
    }

    list(): PhoneAccessSession[] {
        return [...this.sessions.values()].map(snapshot);
    }

    authenticate(token: string | undefined): PhoneAuthResult {
        const match = phoneTokenPattern.exec(token ?? "");
        if (!match) return { ok: false, reason: "unpaired" };
        const [, id, suppliedSecret] = match;
        const entry = id ? this.sessions.get(id) : undefined;
        // Verify secret in constant time before revealing expiry or revocation state.
        if (!entry || !tokenMatches(suppliedSecret, entry.secret)) {
            return { ok: false, reason: "unpaired" };
        }
        if (entry.revokedAt !== undefined) return { ok: false, reason: "revoked" };
        const now = this.clock();
        if (now >= entry.expiresAt) return { ok: false, reason: "expired" };
        entry.lastSeenAt = now;
        return { ok: true, session: snapshot(entry), secret: entry.secret };
    }

    /**
     * Looks up a session record for verifying a previously issued file navigation grant.
     * Callers must validate the HMAC using `secret` before inspecting `status` or calling `touch`.
     */
    lookupForGrant(id: string): { session: PhoneAccessSession; secret: string; status: "active" | "expired" | "revoked" } | undefined {
        const entry = this.sessions.get(id);
        if (!entry) return undefined;
        const now = this.clock();
        const status = entry.revokedAt !== undefined ? "revoked" : now >= entry.expiresAt ? "expired" : "active";
        return { session: snapshot(entry), secret: entry.secret, status };
    }

    touch(id: string) {
        const entry = this.sessions.get(id);
        if (entry && entry.revokedAt === undefined) entry.lastSeenAt = this.clock();
    }

    private evictIfFull(now: number) {
        if (this.sessions.size < this.maxSessions) return;
        for (const [id, entry] of this.sessions) {
            if (entry.revokedAt !== undefined || now >= entry.expiresAt) {
                this.sessions.delete(id);
                if (this.sessions.size < this.maxSessions) return;
            }
        }
        const oldest = this.sessions.keys().next().value;
        if (oldest) this.sessions.delete(oldest);
    }
}
