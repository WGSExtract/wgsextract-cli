import { createHash, randomBytes, timingSafeEqual } from "node:crypto";
import { chmod, lstat, mkdir, open, readFile, rename, rm } from "node:fs/promises";
import type { IncomingMessage } from "node:http";
import path from "node:path";
import { errnoCode, HttpError } from "./errors.js";

export const REMOTE_SESSION_COOKIE = "wgse_session";
export const SESSION_LIFETIME_SECONDS = 30 * 24 * 60 * 60;
const SESSION_LIFETIME_MS = SESSION_LIFETIME_SECONDS * 1000;
const DEFAULT_RATE_LIMIT_WINDOW_MS = 15 * 60 * 1000;
const DEFAULT_MAX_ATTEMPTS_PER_IP = 5;
const DEFAULT_MAX_GLOBAL_ATTEMPTS = 20;
const MAX_ACTIVE_SESSIONS = 64;
const LAST_SEEN_PERSIST_INTERVAL_MS = 30_000;
const DEFAULT_EXPIRY_CHECK_INTERVAL_MS = 30_000;

export interface TrackedRemoteResponse {
    readonly destroyed?: boolean;
    readonly writableEnded?: boolean;
    destroy?: (error?: Error) => unknown;
    once?: (event: string, listener: () => void) => unknown;
    off?: (event: string, listener: () => void) => unknown;
}

const SESSION_VALUE_PATTERN = /^([a-f0-9]{32})\.([A-Za-z0-9_-]{43})$/;
const SESSION_ID_PATTERN = /^[a-f0-9]{32}$/;
const DUMMY_HASH = Buffer.alloc(32);

export interface RemoteSessionSummary {
    id: string;
    device: string;
    createdAt: string;
    lastSeenAt: string;
    expiresAt: string;
}

interface StoredSession extends RemoteSessionSummary {
    secretHash: string;
    passwordFingerprint: string;
    lastPersistedSeenMs?: number;
}

export interface RemoteAccessStoreOptions {
    storePath?: () => string;
    now?: () => number;
    maxAttempts?: number;
    maxGlobalAttempts?: number;
    windowMs?: number;
    expiryCheckIntervalMs?: number;
}

function hashSecret(secret: string): Buffer {
    return createHash("sha256").update(secret).digest();
}

export function extractNamedCookies(cookieHeader: string | undefined, name: string): string[] {
    if (!cookieHeader) return [];
    const prefix = `${name}=`;
    const values: string[] = [];
    for (const part of cookieHeader.split(";")) {
        const trimmed = part.trim();
        if (trimmed.startsWith(prefix)) values.push(trimmed.slice(prefix.length));
    }
    return values;
}

export function hasSessionCookie(request: Pick<IncomingMessage, "headers">): boolean {
    return extractNamedCookies(request.headers.cookie, REMOTE_SESSION_COOKIE).length > 0;
}

export function parseSessionCookie(cookieHeader: string | undefined): { id: string; secret: string } | "duplicate" | undefined {
    const values = extractNamedCookies(cookieHeader, REMOTE_SESSION_COOKIE);
    if (values.length === 0) return undefined;
    if (values.length > 1) return "duplicate";
    const match = SESSION_VALUE_PATTERN.exec(values[0] ?? "");
    if (!match || !match[1] || !match[2]) return undefined;
    return { id: match[1], secret: match[2] };
}

export function buildSessionCookie(value: string, options: { https: boolean; clear?: boolean }): string {
    const secure = options.https ? "; Secure" : "";
    if (options.clear) {
        return `${REMOTE_SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict${secure}`;
    }
    return `${REMOTE_SESSION_COOKIE}=${value}; Path=/; Max-Age=${SESSION_LIFETIME_SECONDS}; HttpOnly; SameSite=Strict${secure}`;
}

export function summarizeDevice(userAgentHeader: string | string[] | undefined): string {
    const raw = Array.isArray(userAgentHeader) ? userAgentHeader[0] : userAgentHeader;
    const ua = (raw ?? "").slice(0, 512);
    const os = /iPhone/i.test(ua) ? "iPhone"
        : /iPad/i.test(ua) ? "iPad"
        : /Android/i.test(ua) ? "Android"
        : /Macintosh|Mac OS X/i.test(ua) ? "macOS"
        : /Windows/i.test(ua) ? "Windows"
        : /CrOS/i.test(ua) ? "ChromeOS"
        : /Linux/i.test(ua) ? "Linux"
        : "";
    const browser = /Edg(?:A|iOS)?\//i.test(ua) ? "Edge"
        : /FxiOS\/|Firefox\//i.test(ua) ? "Firefox"
        : /CriOS\/|Chrome\//i.test(ua) ? "Chrome"
        : /Safari\//i.test(ua) && !/Chrome|Chromium/i.test(ua) ? "Safari"
        : "";
    if (os && browser) return `${os} · ${browser}`;
    if (os) return os;
    if (browser) return browser;
    return "Other device";
}

const remoteJobReadPattern = /^\/api\/next\/jobs\/[A-Za-z0-9-]+(?:\/(?:events|outputs|relatedness|report|variants))?$/;
const remoteFileRoutePattern = /^\/api\/next\/files\/(?:jobs\/[A-Za-z0-9-]+\/[A-Za-z0-9_-]{43}|library\/[a-f0-9]{64})\/(?:view|download)$/;
const remotePersonPhotoPattern = /^\/api\/next\/people\/(?:[a-f0-9]{32}|[a-f0-9]{64})\/photo$/;

/**
 * Strict allow-list of API routes accessible to a signed-in remote session.
 * Remote sessions may browse the Library and view or download results within allowed folders,
 * and may never submit/cancel jobs, change settings, or remove anything.
 */
export function isRemoteSessionAllowedRoute(method: string, pathname: string): boolean {
    if (method === "GET") {
        return pathname === "/api/remote-access/status"
            || pathname === "/api/locales"
            || pathname === "/api/next/library"
            || pathname === "/api/next/jobs"
            || remoteJobReadPattern.test(pathname)
            || remoteFileRoutePattern.test(pathname)
            || remotePersonPhotoPattern.test(pathname);
    }
    if (method === "HEAD") {
        return remoteFileRoutePattern.test(pathname)
            || remotePersonPhotoPattern.test(pathname);
    }
    if (method === "POST") {
        return pathname === "/api/remote-access/logout"
            || pathname === "/api/next/settings"
            || pathname === "/api/next/docs/link"
            || remoteFileRoutePattern.test(pathname);
    }
    return false;
}

export function isValidSessionId(value: unknown): value is string {
    return typeof value === "string" && SESSION_ID_PATTERN.test(value);
}

/**
 * A session store file exists but can't be read or parsed. Its sessions are unknown, not absent, so no session change
 * is written to it until a read succeeds; writing the empty in-memory snapshot would sign out other devices (#2377).
 * Only Sign out all, which enable, password change and disable also run, replaces it: an empty file is what signing
 * out every device leaves. Until that replacement succeeds, the file stays unreadable even once it can be read (#2398).
 */
export class RemoteSessionStoreUnreadableError extends HttpError {
    constructor(cause?: unknown) {
        super(
            500,
            "Couldn't read the remote access sessions file, so it wasn't changed.",
            "remote_session_store_unreadable",
        );
        if (cause !== undefined) this.cause = cause;
    }
}

function toSummary(session: StoredSession): RemoteSessionSummary {
    return {
        id: session.id,
        device: session.device,
        createdAt: session.createdAt,
        lastSeenAt: session.lastSeenAt,
        expiresAt: session.expiresAt,
    };
}

export class RemoteAccessStore {
    private readonly storePath: (() => string) | undefined;
    private readonly now: () => number;
    private readonly maxAttempts: number;
    private readonly maxGlobalAttempts: number;
    private readonly windowMs: number;
    private readonly expiryCheckIntervalMs: number;
    private loadedPath: string | undefined;
    /** Set while the loaded store file's last read failed: its sessions are unknown, so nothing may persist over it. */
    private loadedStoreReadError: RemoteSessionStoreUnreadableError | undefined;
    private loadingPath: string | undefined;
    private loadingPromise: Promise<void> | undefined;
    private sessions = new Map<string, StoredSession>();
    /**
     * Session IDs removed from memory whose removal has not reached the store file yet, keyed by store file.
     * Kept until a later write succeeds so a failed write can't let a restart restore a revoked session.
     */
    private pendingRevocations = new Map<string, Set<string>>();
    /**
     * Store files each known session was loaded from or created in; a copied bundle store can hold the same session.
     * A revocation after a workspace or bundle switch uses them to reach every file the session is in, not only the
     * newly active one (#2358).
     */
    private sessionStoreFiles = new Map<string, Set<string>>();
    private activeResponses = new Map<string, Set<TrackedRemoteResponse>>();
    private expiryTimer: ReturnType<typeof setTimeout> | undefined;
    /**
     * One queue per store file for writes and load reads. A read can't overlap a write to the same file, so a
     * load never applies an old read after that write has already cleared the pending revocations it removed.
     */
    private storeFileQueues = new Map<string, Promise<void>>();
    /**
     * Unreadable store files Sign out all must replace with an empty list, kept until a replacement succeeds and
     * mirrored on disk by a marker beside each file. A load of one reads no sessions and stays unreadable, so neither
     * a read that finishes before the replacement nor one after a failed replacement signs its old sessions back in,
     * and every later write of pending revocations retries the replacement (#2377, #2398).
     */
    private signOutAllIntents = new Set<string>();
    /**
     * Store files whose Sign out all marker this process has read. Only this process writes or removes markers after
     * that, and the intents above hold the same state, so each file's marker is read once rather than on every load.
     */
    private signOutAllMarkersRead = new Set<string>();
    /** Store files with a Sign out all intent whose marker couldn't be written, so a restart would lose the intent. */
    private signOutAllMarkerFailures = new Set<string>();
    private failedByClient = new Map<string, number[]>();
    private failedGlobal: number[] = [];
    private inFlightByClient = new Map<string, Set<symbol>>();
    private inFlightGlobal = new Set<symbol>();

    constructor(options: RemoteAccessStoreOptions = {}) {
        this.storePath = options.storePath;
        this.now = options.now ?? (() => Date.now());
        this.maxAttempts = options.maxAttempts ?? DEFAULT_MAX_ATTEMPTS_PER_IP;
        this.maxGlobalAttempts = options.maxGlobalAttempts ?? DEFAULT_MAX_GLOBAL_ATTEMPTS;
        this.windowMs = options.windowMs ?? DEFAULT_RATE_LIMIT_WINDOW_MS;
        this.expiryCheckIntervalMs = options.expiryCheckIntervalMs ?? DEFAULT_EXPIRY_CHECK_INTERVAL_MS;
    }

    private enqueueStoreFileWork<T>(target: string, work: () => Promise<T>): Promise<T> {
        const result = (this.storeFileQueues.get(target) ?? Promise.resolve()).then(work);
        const settled = result.then(() => undefined, () => undefined);
        this.storeFileQueues.set(target, settled);
        void settled.then(() => {
            if (this.storeFileQueues.get(target) === settled) this.storeFileQueues.delete(target);
        });
        return result;
    }

    /**
     * Reads a store file's sessions, or undefined when the file doesn't exist. A read error or contents that aren't a
     * JSON array throw RemoteSessionStoreUnreadableError, so a load and a revocation rewrite can tell them from an
     * empty file and fail closed (#2377).
     */
    private async readStoredSessions(target: string): Promise<Map<string, StoredSession> | undefined> {
        let parsed: unknown;
        try {
            parsed = JSON.parse(await readFile(target, "utf8"));
        } catch (error) {
            if (errnoCode(error) === "ENOENT") return undefined;
            throw new RemoteSessionStoreUnreadableError(error);
        }
        if (!Array.isArray(parsed)) throw new RemoteSessionStoreUnreadableError();
        const storedSessions = new Map<string, StoredSession>();
        for (const item of parsed) {
            if (isStoredSession(item)) {
                storedSessions.set(item.id, item);
            }
        }
        return storedSessions;
    }

    /** Loads a store file's sessions without its pending revocations; `readError` marks a failed read, not an empty file. */
    private async readStoreFile(target: string): Promise<{
        sessions: Map<string, StoredSession>;
        readError?: RemoteSessionStoreUnreadableError;
    }> {
        let loadedSessions: Map<string, StoredSession>;
        try {
            // A marker left by an earlier process whose Sign out all couldn't replace the file (#2398).
            if (!this.signOutAllMarkersRead.has(target)) {
                if (await hasSignOutAllMarker(target)) this.signOutAllIntents.add(target);
                this.signOutAllMarkersRead.add(target);
            }
            loadedSessions = await this.readStoredSessions(target) ?? new Map<string, StoredSession>();
        } catch (error) {
            const readError = error instanceof RemoteSessionStoreUnreadableError
                ? error
                : new RemoteSessionStoreUnreadableError(error);
            return { sessions: new Map(), readError };
        }
        // Stay unreadable until a replacement succeeds and clears the error; a
        // read that lands first, or after a failed replacement, must not mark
        // the file readable, or Sign out all would fail open.
        if (this.signOutAllIntents.has(target)) {
            return { sessions: new Map(), readError: new RemoteSessionStoreUnreadableError() };
        }
        for (const id of this.pendingRevocations.get(target) ?? []) {
            loadedSessions.delete(id);
        }
        return { sessions: loadedSessions };
    }

    private async ensureLoaded(): Promise<void> {
        const target = this.storePath?.();
        // A store file whose last read failed is read again, so a transient error doesn't outlive the next request.
        if (!target || (this.loadedPath === target && !this.loadedStoreReadError && !this.loadingPromise)) return;
        if (this.loadingPromise && this.loadingPath === target) {
            return this.loadingPromise;
        }
        const previousLoad = this.loadingPromise;
        this.loadingPath = target;
        const load = (async () => {
            if (previousLoad) await previousLoad.catch(() => undefined);
            if (this.loadedPath === target && !this.loadedStoreReadError) return;
            const { sessions: loadedSessions, readError } = await this.enqueueStoreFileWork(
                target,
                () => this.readStoreFile(target),
            );
            this.sessions = loadedSessions;
            this.loadedPath = target;
            this.loadedStoreReadError = readError;
            // A failed read authenticates no session from the file, but the sessions it held are still on disk, so keep
            // their store file associations for a later revocation to rewrite (#2358).
            if (readError) return;
            for (const id of [...this.sessionStoreFiles.keys()]) {
                if (!loadedSessions.has(id)) this.forgetSessionStoreFile(id, target);
            }
            for (const id of loadedSessions.keys()) this.addSessionStoreFile(id, target);
        })();
        const tracked = load.finally(() => {
            if (this.loadingPromise === tracked) {
                this.loadingPromise = undefined;
                this.loadingPath = undefined;
            }
        });
        this.loadingPromise = tracked;
        return tracked;
    }

    /** Atomically replaces a store file; callers run it through that file's queue. */
    private async writeStoreFile(target: string, serialized: string): Promise<void> {
        await mkdir(path.dirname(target), { recursive: true });
        const temp = `${target}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`;
        try {
            const handle = await open(temp, "w", 0o600);
            try {
                await handle.writeFile(serialized, "utf8");
                // Flush before the rename, so a crash can't leave an empty store file in place of the old one.
                await handle.sync();
            } catch (error) {
                // A close error here would hide why the write failed.
                await handle.close().catch(() => undefined);
                throw error;
            }
            await handle.close();
            if (process.platform !== "win32") await chmod(temp, 0o600).catch(() => undefined);
            await rename(temp, target);
        } catch (error) {
            await rm(temp, { force: true }).catch(() => undefined);
            throw error;
        }
    }

    private clearPendingRevocations(target: string, written: readonly string[]): void {
        const pending = this.pendingRevocations.get(target);
        if (!pending) return;
        for (const id of written) pending.delete(id);
        if (pending.size === 0) this.pendingRevocations.delete(target);
    }

    /**
     * Persists the in-memory sessions only to the file they were loaded from, through its per-file queue. Rejects
     * without writing when that file's last read failed, since the empty snapshot isn't its sessions (#2377).
     */
    private persist(): Promise<void> {
        const target = this.loadedPath;
        if (!target) return Promise.resolve();
        if (this.loadedStoreReadError) return Promise.reject(this.loadedStoreReadError);
        const flushedRevocations = [...(this.pendingRevocations.get(target) ?? [])];
        const serialized = serializeSessions(this.sessions.values());
        return this.enqueueStoreFileWork(target, async () => {
            await this.writeStoreFile(target, serialized);
            this.clearPendingRevocations(target, flushedRevocations);
        });
    }

    /**
     * Writes the pending revocations of a store file that isn't loaded, or whose load failed: through its queue it
     * reads the file and writes back only that file's own sessions without them, so no other store's sessions reach
     * it (#2342). A read that fails again rejects without writing and keeps the revocations pending (#2377).
     */
    private rewriteStoreFileFromDisk(target: string): Promise<void> {
        return this.enqueueStoreFileWork(target, async () => {
            const stored = await this.readStoredSessions(target);
            const revoked = [...(this.pendingRevocations.get(target) ?? [])];
            const remaining = [...(stored?.values() ?? [])].filter((session) => !revoked.includes(session.id));
            if (stored && remaining.length < stored.size) await this.writeStoreFile(target, serializeSessions(remaining));
            this.clearPendingRevocations(target, revoked);
        });
    }

    /**
     * Sign out all's write for a store file whose read failed: its sessions are unknown, so it is replaced with an empty
     * list through its queue. Once written, its Sign out all intent, read error and pending revocations are cleared,
     * since none of its old sessions are left in it (#2377). A failed replacement keeps the intent for a retry (#2398).
     */
    private replaceUnreadableStoreFile(target: string): Promise<void> {
        return this.enqueueStoreFileWork(target, async () => {
            // A concurrent retry queued before an earlier replacement succeeded has nothing left to do. Writing the
            // marker again would leave it behind if this replacement failed, blocking sign-in after a restart.
            if (!this.signOutAllIntents.has(target)) return;
            const marker = signOutAllMarkerPath(target);
            // Written first, so a restart after a failed replacement or a crash still honours the intent. The
            // replacement is what signs the sessions out, so a marker that can't be written doesn't stop it; the
            // status reports that the intent won't survive a restart until the replacement succeeds.
            try {
                await this.writeStoreFile(marker, "");
                await syncDirectory(path.dirname(marker));
                this.signOutAllMarkerFailures.delete(target);
            } catch {
                this.signOutAllMarkerFailures.add(target);
            }
            await this.writeStoreFile(target, serializeSessions([]));
            // The empty store must be on disk before its marker goes, or a power loss could bring the old sessions
            // back without their intent. A failed sync keeps the intent for a retry.
            await syncDirectory(path.dirname(target));
            await rm(marker, { force: true });
            // Best effort: losing the removal only leaves a marker for an already-empty store, cleared on retry.
            await syncDirectory(path.dirname(marker)).catch(() => undefined);
            this.signOutAllIntents.delete(target);
            this.signOutAllMarkerFailures.delete(target);
            this.pendingRevocations.delete(target);
            for (const id of [...this.sessionStoreFiles.keys()]) this.forgetSessionStoreFile(id, target);
            if (this.loadedPath === target) this.loadedStoreReadError = undefined;
        });
    }

    private addSessionStoreFile(id: string, target: string): void {
        let storeFiles = this.sessionStoreFiles.get(id);
        if (!storeFiles) {
            storeFiles = new Set();
            this.sessionStoreFiles.set(id, storeFiles);
        }
        storeFiles.add(target);
    }

    private forgetSessionStoreFile(id: string, target: string): void {
        const storeFiles = this.sessionStoreFiles.get(id);
        if (!storeFiles) return;
        storeFiles.delete(target);
        if (storeFiles.size === 0) this.sessionStoreFiles.delete(id);
    }

    /** Records a session as revoked in one store file until a write of that file succeeds. */
    private addPendingRevocation(target: string, id: string): void {
        this.forgetSessionStoreFile(id, target);
        let pending = this.pendingRevocations.get(target);
        if (!pending) {
            pending = new Set();
            this.pendingRevocations.set(target, pending);
        }
        pending.add(id);
    }

    /** Removes a session from memory and records it as pending for the loaded store file until a write succeeds. */
    private removeSession(id: string): boolean {
        if (!this.sessions.delete(id)) return false;
        const target = this.loadedPath;
        if (target) this.addPendingRevocation(target, id);
        return true;
    }

    /**
     * Writes every store file's pending revocations, each through its own queue: the loaded file from memory and any
     * other file, or a loaded file whose read failed, by rewriting it from disk. A file with a Sign out all intent is
     * replaced with an empty list instead. Rejects with the first failure once all writes have settled.
     */
    private async writePendingRevocations(): Promise<void> {
        const targets = new Set([...this.pendingRevocations.keys(), ...this.signOutAllIntents]);
        const results = await Promise.allSettled([...targets].map((target) => {
            if (this.signOutAllIntents.has(target)) return this.replaceUnreadableStoreFile(target);
            return target === this.loadedPath && !this.loadedStoreReadError
                ? this.persist()
                : this.rewriteStoreFileFromDisk(target);
        }));
        const failure = results.find((result): result is PromiseRejectedResult => result.status === "rejected");
        if (failure) throw failure.reason;
    }

    /** The read error of the active store file's last load, while its sessions are unknown; undefined once a read succeeds. */
    activeStoreReadError(): RemoteSessionStoreUnreadableError | undefined {
        return this.loadedStoreReadError;
    }

    /**
     * True while a sign-out removed a session from memory but its removal hasn't been saved to its store file, or a
     * Sign out all hasn't replaced a store file it couldn't read.
     */
    hasPendingRevocations(): boolean {
        return this.pendingRevocations.size > 0 || this.signOutAllIntents.size > 0;
    }

    /** True while a Sign out all hasn't replaced a store file and couldn't write the marker that keeps it after a restart. */
    hasSignOutAllNotDurable(): boolean {
        return this.signOutAllMarkerFailures.size > 0;
    }

    private isSessionExpired(session: StoredSession, nowMs = this.now()): boolean {
        const expiresMs = Date.parse(session.expiresAt);
        return !Number.isFinite(expiresMs) || expiresMs <= nowMs;
    }

    private destroyResponse(response: TrackedRemoteResponse): void {
        if (!response.destroyed && !response.writableEnded && typeof response.destroy === "function") {
            response.destroy();
        }
    }

    private destroySessionResponses(sessionId: string): void {
        const responses = this.activeResponses.get(sessionId);
        if (!responses) return;
        this.activeResponses.delete(sessionId);
        for (const response of [...responses]) {
            this.destroyResponse(response);
        }
        this.updateExpiryTimer();
    }

    destroyActiveResponses(): void {
        if (this.activeResponses.size === 0) return;
        const all = [...this.activeResponses.values()].flatMap((set) => [...set]);
        this.activeResponses.clear();
        for (const response of all) {
            this.destroyResponse(response);
        }
        this.updateExpiryTimer();
    }

    private updateExpiryTimer(): void {
        if (this.expiryTimer) {
            clearTimeout(this.expiryTimer);
            this.expiryTimer = undefined;
        }
        if (this.activeResponses.size === 0) return;
        const nowMs = this.now();
        let earliestRemaining = this.expiryCheckIntervalMs;
        for (const sessionId of this.activeResponses.keys()) {
            const session = this.sessions.get(sessionId);
            if (!session) {
                earliestRemaining = 0;
                break;
            }
            const expiresMs = Date.parse(session.expiresAt);
            const remaining = Number.isFinite(expiresMs) ? expiresMs - nowMs : 0;
            if (remaining < earliestRemaining) {
                earliestRemaining = remaining;
            }
        }
        const delay = Math.max(1, Math.min(earliestRemaining, this.expiryCheckIntervalMs));
        this.expiryTimer = setTimeout(() => {
            this.expiryTimer = undefined;
            void this.sweepExpired();
        }, delay);
        this.expiryTimer.unref?.();
    }

    /**
     * Tracks an open HTTP response/stream belonging to a remote session so it is destroyed
     * immediately when that session is revoked, expires, or remote access is rotated/disabled.
     * Returns a release callback, or undefined if the session is no longer active.
     */
    trackResponse(sessionId: string, response: TrackedRemoteResponse): (() => void) | undefined {
        const session = this.sessions.get(sessionId);
        if (!session || this.isSessionExpired(session)) {
            if (session) {
                this.removeSession(sessionId);
                void this.persist().catch(() => undefined);
            }
            this.destroySessionResponses(sessionId);
            return undefined;
        }
        if (response.destroyed || response.writableEnded) {
            return () => {};
        }
        let responses = this.activeResponses.get(sessionId);
        if (!responses) {
            responses = new Set();
            this.activeResponses.set(sessionId, responses);
        }
        responses.add(response);
        let released = false;
        const release = () => {
            if (released) return;
            released = true;
            response.off?.("close", release);
            response.off?.("finish", release);
            const current = this.activeResponses.get(sessionId);
            if (current) {
                current.delete(response);
                if (current.size === 0) {
                    this.activeResponses.delete(sessionId);
                }
            }
            this.updateExpiryTimer();
        };
        response.once?.("close", release);
        response.once?.("finish", release);
        this.updateExpiryTimer();
        return release;
    }

    async sweepExpired(): Promise<void> {
        const nowMs = this.now();
        const expiredIds: string[] = [];
        for (const sessionId of [...this.activeResponses.keys()]) {
            const session = this.sessions.get(sessionId);
            if (!session || this.isSessionExpired(session, nowMs)) {
                expiredIds.push(sessionId);
            }
        }
        let removedAny = false;
        for (const sessionId of expiredIds) {
            if (this.removeSession(sessionId)) {
                removedAny = true;
            }
            this.destroySessionResponses(sessionId);
        }
        if (removedAny) {
            await this.persist().catch(() => undefined);
        }
        this.updateExpiryTimer();
    }

    private prune(currentPasswordFingerprint: string): boolean {
        const currentMs = this.now();
        let changed = false;
        for (const [id, session] of this.sessions) {
            if (this.isSessionExpired(session, currentMs) || session.passwordFingerprint !== currentPasswordFingerprint) {
                this.removeSession(id);
                this.destroySessionResponses(id);
                changed = true;
            }
        }
        for (const id of [...this.activeResponses.keys()]) {
            if (!this.sessions.has(id)) {
                this.destroySessionResponses(id);
            }
        }
        return changed;
    }

    async listSessions(currentPasswordFingerprint: string): Promise<RemoteSessionSummary[]> {
        await this.ensureLoaded();
        const currentMs = this.now();
        return [...this.sessions.values()]
            .filter((session) => (
                !this.isSessionExpired(session, currentMs)
                && session.passwordFingerprint === currentPasswordFingerprint
            ))
            .sort((left, right) => right.lastSeenAt.localeCompare(left.lastSeenAt))
            .map(toSummary);
    }

    async createSession(
        currentPasswordFingerprint: string,
        userAgent: string | string[] | undefined,
    ): Promise<{ session: RemoteSessionSummary; cookieValue: string }> {
        await this.ensureLoaded();
        if (this.loadedStoreReadError) throw this.loadedStoreReadError;
        this.prune(currentPasswordFingerprint);
        if (this.sessions.size >= MAX_ACTIVE_SESSIONS) {
            const oldest = [...this.sessions.values()].sort((a, b) => a.lastSeenAt.localeCompare(b.lastSeenAt))[0];
            if (oldest) {
                this.removeSession(oldest.id);
                this.destroySessionResponses(oldest.id);
            }
        }
        const nowMs = this.now();
        const id = randomBytes(16).toString("hex");
        const secret = randomBytes(32).toString("base64url");
        const nowIso = new Date(nowMs).toISOString();
        const stored: StoredSession = {
            id,
            device: summarizeDevice(userAgent),
            createdAt: nowIso,
            lastSeenAt: nowIso,
            expiresAt: new Date(nowMs + SESSION_LIFETIME_MS).toISOString(),
            secretHash: hashSecret(secret).toString("hex"),
            passwordFingerprint: currentPasswordFingerprint,
            lastPersistedSeenMs: nowMs,
        };
        this.sessions.set(id, stored);
        if (this.loadedPath) this.addSessionStoreFile(id, this.loadedPath);
        await this.persist();
        return { session: toSummary(stored), cookieValue: `${id}.${secret}` };
    }

    async authenticate(
        cookieHeader: string | undefined,
        currentPasswordFingerprint: string,
    ): Promise<RemoteSessionSummary | undefined> {
        const parsed = parseSessionCookie(cookieHeader);
        if (!parsed || parsed === "duplicate") return undefined;
        await this.ensureLoaded();
        const candidate = this.sessions.get(parsed.id);
        const suppliedHash = hashSecret(parsed.secret);
        const storedHash = candidate ? Buffer.from(candidate.secretHash, "hex") : DUMMY_HASH;
        const hashMatches = storedHash.length === suppliedHash.length && timingSafeEqual(suppliedHash, storedHash);
        if (!candidate || !hashMatches) return undefined;
        const nowMs = this.now();
        if (this.isSessionExpired(candidate, nowMs) || candidate.passwordFingerprint !== currentPasswordFingerprint) {
            this.removeSession(candidate.id);
            this.destroySessionResponses(candidate.id);
            await this.persist();
            return undefined;
        }
        candidate.lastSeenAt = new Date(nowMs).toISOString();
        if (candidate.lastPersistedSeenMs === undefined || nowMs - candidate.lastPersistedSeenMs >= LAST_SEEN_PERSIST_INTERVAL_MS) {
            candidate.lastPersistedSeenMs = nowMs;
            await this.persist();
        }
        return toSummary(candidate);
    }

    /**
     * Revokes one session in every store file it was loaded from or created in, even after a workspace or bundle
     * switch made another store file active. Also writes any revocations an earlier failed write left pending,
     * even when this session is already gone, so a retry only succeeds once they are on disk. An active store file
     * whose read failed may hold the session too, so it is rewritten from disk, or the revocation fails (#2377).
     */
    async revokeSession(id: string): Promise<boolean> {
        this.destroySessionResponses(id);
        await this.ensureLoaded();
        const sessionStoreFiles = [...(this.sessionStoreFiles.get(id) ?? [])];
        const removed = this.removeSession(id) || sessionStoreFiles.length > 0;
        for (const storeFile of sessionStoreFiles) this.addPendingRevocation(storeFile, id);
        if (this.loadedPath && this.loadedStoreReadError) this.addPendingRevocation(this.loadedPath, id);
        this.destroySessionResponses(id);
        await this.writePendingRevocations();
        return removed;
    }

    /**
     * Revokes every session in every store file this process has loaded or created sessions in, not only the active
     * one. An active store file that can't be read is replaced with an empty list, since its unknown sessions are all
     * meant to be signed out; only a failed replacement rejects, and its intent stays until a retry replaces it (#2377,
     * #2398).
     */
    async revokeAll(): Promise<void> {
        this.destroyActiveResponses();
        await this.ensureLoaded();
        // Decide on this load's result: a concurrent request's retry can clear the read error before the writes below,
        // but this process never knew the file's sessions, so only replacing it signs them out.
        if (this.loadedPath && this.loadedStoreReadError) this.signOutAllIntents.add(this.loadedPath);
        for (const id of [...this.sessions.keys()]) this.removeSession(id);
        for (const [id, storeFiles] of [...this.sessionStoreFiles]) {
            for (const storeFile of [...storeFiles]) this.addPendingRevocation(storeFile, id);
        }
        this.destroyActiveResponses();
        await this.writePendingRevocations();
    }

    /**
     * Writes revocations that an earlier failed write left pending in any store file, and retries Sign out all's
     * replacement of any it couldn't replace; resolves only once they are on disk.
     */
    async flushPendingRevocations(): Promise<void> {
        await this.ensureLoaded();
        await this.writePendingRevocations();
    }

    checkRateLimit(clientKey: string): { allowed: true } | { allowed: false; retryAfterSeconds: number } {
        const nowMs = this.now();
        const cutoff = nowMs - this.windowMs;
        this.failedGlobal = this.failedGlobal.filter((ts) => ts > cutoff);
        const recent = (this.failedByClient.get(clientKey) ?? []).filter((ts) => ts > cutoff);
        if (recent.length > 0) this.failedByClient.set(clientKey, recent);
        else this.failedByClient.delete(clientKey);
        const clientInFlight = this.inFlightByClient.get(clientKey)?.size ?? 0;
        if (recent.length + clientInFlight >= this.maxAttempts) {
            const oldest = recent[0];
            const retryAfterSeconds = oldest !== undefined
                ? Math.max(1, Math.ceil((oldest + this.windowMs - nowMs) / 1000))
                : 1;
            return { allowed: false, retryAfterSeconds };
        }
        if (this.failedGlobal.length + this.inFlightGlobal.size >= this.maxGlobalAttempts) {
            const oldest = this.failedGlobal[0];
            const retryAfterSeconds = oldest !== undefined
                ? Math.max(1, Math.ceil((oldest + this.windowMs - nowMs) / 1000))
                : 1;
            return { allowed: false, retryAfterSeconds };
        }
        return { allowed: true };
    }

    /**
     * Synchronously reserves per-IP and global rate-limit capacity before any async body read
     * or scrypt verification so concurrent requests cannot bypass either limit.
     */
    reserveLoginAttempt(clientKey: string):
        | { allowed: true; finalize: (outcome: "succeeded" | "failed" | "aborted") => void }
        | { allowed: false; retryAfterSeconds: number } {
        const check = this.checkRateLimit(clientKey);
        if (!check.allowed) return check;
        const token = Symbol("login-attempt");
        this.inFlightGlobal.add(token);
        let clientTokens = this.inFlightByClient.get(clientKey);
        if (!clientTokens) {
            clientTokens = new Set();
            this.inFlightByClient.set(clientKey, clientTokens);
        }
        clientTokens.add(token);
        let settled = false;
        return {
            allowed: true,
            finalize: (outcome) => {
                if (settled) return;
                settled = true;
                this.inFlightGlobal.delete(token);
                const tokens = this.inFlightByClient.get(clientKey);
                if (tokens) {
                    tokens.delete(token);
                    if (tokens.size === 0) this.inFlightByClient.delete(clientKey);
                }
                if (outcome === "failed") {
                    this.recordFailedAttempt(clientKey);
                } else if (outcome === "succeeded") {
                    this.clearRateLimit(clientKey);
                }
            },
        };
    }

    recordFailedAttempt(clientKey: string): void {
        const nowMs = this.now();
        const cutoff = nowMs - this.windowMs;
        const recent = (this.failedByClient.get(clientKey) ?? []).filter((ts) => ts > cutoff);
        recent.push(nowMs);
        this.failedByClient.set(clientKey, recent);
        this.failedGlobal = this.failedGlobal.filter((ts) => ts > cutoff);
        this.failedGlobal.push(nowMs);
    }

    clearRateLimit(clientKey: string): void {
        this.failedByClient.delete(clientKey);
    }
}

/** Marks beside a store file that Sign out all still has to replace it, so the intent survives a restart (#2398). */
function signOutAllMarkerPath(target: string): string {
    return `${target}.sign-out-all`;
}

/**
 * True when a Sign out all marker is beside the store file. A marker that isn't a regular file isn't one this app wrote,
 * so the store reads as unreadable with that cause rather than keeping an intent; a directory there also stops Sign out
 * all from removing it (#2398).
 */
async function hasSignOutAllMarker(target: string): Promise<boolean> {
    const marker = signOutAllMarkerPath(target);
    let isFile: boolean;
    try {
        isFile = (await lstat(marker)).isFile();
    } catch (error) {
        if (errnoCode(error) === "ENOENT") return false;
        throw new RemoteSessionStoreUnreadableError(error);
    }
    if (isFile) return true;
    throw new RemoteSessionStoreUnreadableError(Object.assign(
        new Error(`The Sign out all marker ${marker} isn't a regular file.`),
        { code: "remote_sign_out_all_marker_not_file" },
    ));
}

/** Flushes a folder's entries, so a rename into it survives a power loss; Windows can't open a folder to sync it. */
async function syncDirectory(directory: string): Promise<void> {
    if (process.platform === "win32") return;
    const handle = await open(directory, "r");
    try {
        await handle.sync();
    } finally {
        await handle.close();
    }
}

function serializeSessions(sessions: Iterable<StoredSession>): string {
    return JSON.stringify(
        [...sessions].map(({ id, device, createdAt, lastSeenAt, expiresAt, secretHash, passwordFingerprint }) => ({
            id, device, createdAt, lastSeenAt, expiresAt, secretHash, passwordFingerprint,
        })),
    );
}

function isStoredSession(value: unknown): value is StoredSession {
    if (!value || typeof value !== "object") return false;
    const item = value as Record<string, unknown>;
    return typeof item.id === "string" && SESSION_ID_PATTERN.test(item.id)
        && typeof item.device === "string"
        && typeof item.createdAt === "string"
        && typeof item.lastSeenAt === "string"
        && typeof item.expiresAt === "string"
        && typeof item.secretHash === "string" && /^[a-f0-9]{64}$/.test(item.secretHash)
        && typeof item.passwordFingerprint === "string" && /^[a-f0-9]{64}$/.test(item.passwordFingerprint);
}

const REMOTE_ERROR_MESSAGE = "Job details are only available on this computer.";
const REMOTE_REQUEST_ERROR_MESSAGE = "Request failed.";
const REMOTE_WARNING_MESSAGE = "Warning details are only available on this computer.";

const SAFE_TOKEN_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$/;
const SAFE_OP_PATTERN = /^[a-z0-9-]+(?:\/[a-z0-9-]+){0,2}$/;
const SAFE_TIMESTAMP_PATTERN = /^\d{4}-\d{2}-\d{2}T[0-9:.+-]+Z?$/;
const SAFE_STAGE_PATTERN = /^(?:tool:[A-Za-z0-9._+-]{1,48}|[A-Za-z0-9][A-Za-z0-9 _.+-]{0,79})$/;
const SAFE_LABEL_PATTERN = /^[A-Za-z0-9][A-Za-z0-9 _().,*+-]{0,127}$/;
const SAFE_POPULATION_KEY_PATTERN = /^[A-Za-z0-9_.-]{1,64}$/;
const SAFE_ANCESTRY_METRIC_PATTERN = /^ancestry_(?:k7|k12|regions)_[A-Za-z0-9_]+$/;
const SAFE_ANCESTRY_SITE_PATTERN = /^ancestry_missing_sites_[a-z_]+$/;
const SAFE_INTEGER_STRING_PATTERN = /^\d+$/;
const SAFE_DECIMAL_STRING_PATTERN = /^\d+(?:\.\d+)?$/;
const SAFE_PERCENT_STRING_PATTERN = /^\d+(?:\.\d+)?%$/;

const STEP_STATUS_VALUES = new Set(["planned", "running", "skipped", "succeeded", "failed"]);
const FRACTION_SCOPE_VALUES = new Set(["job", "step"]);

const REMOTE_STRING_METRIC_KEYS = new Set([
    "aligner", "types", "engine", "sample", "reference_build", "annotations_applied",
    "vcf_sample", "freemix_confidence", "haplogroup", "haplogroup_marker",
    "mt_contamination", "panel", "ancestry_build", "ancestry_confidence",
]);
const REMOTE_NUMERIC_METRIC_KEYS = new Set([
    "autosomal_called", "ard_mapped", "mean_depth", "records", "mapped_records",
    "unmapped_records", "variants", "inputs", "succeeded", "skipped", "failed",
    "rows", "findings", "denovo_variants", "recessive_variants", "comphet_variants",
    "annotations_skipped", "annotations_failed", "total_sequences", "modules_pass",
    "modules_warn", "modules_fail", "reads_before_filtering", "reads_after_filtering",
    "q30_rate_after_filtering", "freemix", "freemix_sites", "samples", "pairs",
    "flagged_pairs", "snps", "indels", "manifests", "removed_indexes", "files",
    "missing_files", "changed_files", "haplogroup_quality", "qc_score", "markers",
    "called", "ancestry_sites", "path_derived_markers", "path_ancestral_markers",
    "terminal_derived_markers", "terminal_ancestral_markers",
]);
const REMOTE_BOOLEAN_METRIC_KEYS = new Set(["vcf_multisample"]);
const PGS_NUMERIC_FIELDS = ["score_sum", "match_rate", "variants_matched", "variants_total", "percentile"] as const;

function isPlainRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === "object" && value !== null && !Array.isArray(value);
}

function safeString(value: unknown, pattern: RegExp): string | undefined {
    return typeof value === "string" && pattern.test(value) ? value : undefined;
}

function finiteNumber(value: unknown): number | undefined {
    return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

function basenameOnly(raw: unknown): string | undefined {
    if (typeof raw !== "string") return undefined;
    const segments = raw.split(/[\\/]+/).filter(Boolean);
    const last = segments.at(-1);
    if (!last || last === "." || last === ".." || last.includes(":")) return undefined;
    return last;
}

function sanitizeRemoteWorkingCopy(value: unknown): Record<string, number> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, number> = {};
    const bytes = finiteNumber(value.bytes);
    if (bytes !== undefined) out.bytes = bytes;
    const idleHours = finiteNumber(value.idle_hours);
    if (idleHours !== undefined) out.idle_hours = idleHours;
    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteProgress(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};
    const stage = safeString(value.stage, SAFE_STAGE_PATTERN);
    if (stage !== undefined) out.stage = stage;
    const step = safeString(value.step, SAFE_STAGE_PATTERN);
    if (step !== undefined) out.step = step;
    if (typeof value.step_status === "string" && STEP_STATUS_VALUES.has(value.step_status)) {
        out.step_status = value.step_status;
    }
    if (typeof value.fraction_scope === "string" && FRACTION_SCOPE_VALUES.has(value.fraction_scope)) {
        out.fraction_scope = value.fraction_scope;
    }
    for (const key of ["fraction", "bytes_done", "bytes_total", "eta_s"] as const) {
        const num = finiteNumber(value[key]);
        if (num !== undefined) out[key] = num;
    }
    // Freeform progress.message may embed raw host filesystem paths; omit it on remote sessions.
    const wc = sanitizeRemoteWorkingCopy(value.working_copy);
    if (wc) out.working_copy = wc;
    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteError(
    value: unknown,
    genericMessage: string = REMOTE_ERROR_MESSAGE,
): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};
    const kind = safeString(value.kind, SAFE_TOKEN_PATTERN);
    if (kind !== undefined) out.kind = kind;
    if (value.code === null) {
        out.code = null;
    } else {
        const code = safeString(value.code, SAFE_TOKEN_PATTERN);
        if (code !== undefined) out.code = code;
    }
    if (typeof value.message === "string" || Object.keys(out).length > 0) {
        out.message = genericMessage;
    }
    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteOutputMetrics(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};
    const format = safeString(value.format, SAFE_TOKEN_PATTERN);
    if (format !== undefined) out.format = format;
    const locus = safeString(value.locus, SAFE_LABEL_PATTERN);
    if (locus !== undefined) out.locus = locus;
    const variants = finiteNumber(value.variants);
    if (variants !== undefined) out.variants = variants;
    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteResultMetrics(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};
    for (const [key, entry] of Object.entries(value)) {
        if (REMOTE_STRING_METRIC_KEYS.has(key)) {
            const label = safeString(entry, SAFE_LABEL_PATTERN);
            if (label !== undefined) out[key] = label;
            continue;
        }
        if (REMOTE_BOOLEAN_METRIC_KEYS.has(key)) {
            if (typeof entry === "boolean") out[key] = entry;
            continue;
        }
        const isNumericAllowed = REMOTE_NUMERIC_METRIC_KEYS.has(key)
            || (SAFE_ANCESTRY_METRIC_PATTERN.test(key) && !key.endsWith("_version"))
            || SAFE_ANCESTRY_SITE_PATTERN.test(key);
        if (isNumericAllowed) {
            const num = finiteNumber(entry);
            if (num !== undefined) out[key] = num;
        }
    }
    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteOutput(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const name = basenameOnly(value.path);
    if (!name) return undefined;
    const out: Record<string, unknown> = { path: name };
    const kind = safeString(value.kind, SAFE_TOKEN_PATTERN);
    if (kind !== undefined) out.kind = kind;
    const role = safeString(value.role, SAFE_TOKEN_PATTERN);
    if (role !== undefined) out.role = role;
    const mtime = safeString(value.mtime, SAFE_TIMESTAMP_PATTERN);
    if (mtime !== undefined) out.mtime = mtime;
    if (typeof value.exists === "boolean") out.exists = value.exists;
    const sizeBytes = finiteNumber(value.size_bytes);
    if (sizeBytes !== undefined) out.size_bytes = sizeBytes;
    const metrics = sanitizeRemoteOutputMetrics(value.metrics);
    if (metrics) out.metrics = metrics;
    return out;
}

function sanitizeRemoteWarning(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};
    const code = safeString(value.code, SAFE_TOKEN_PATTERN);
    if (code !== undefined) out.code = code;
    const kind = safeString(value.kind, SAFE_TOKEN_PATTERN);
    if (kind !== undefined) out.kind = kind;
    if (typeof value.message === "string" || Object.keys(out).length > 0) {
        out.message = REMOTE_WARNING_MESSAGE;
    }
    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteScoreRow(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};
    const pgsId = safeString(value.pgs_id, SAFE_TOKEN_PATTERN);
    if (pgsId !== undefined) out.pgs_id = pgsId;
    for (const key of PGS_NUMERIC_FIELDS) {
        const num = finiteNumber(value[key]);
        if (num !== undefined) out[key] = num;
    }
    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteDetails(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};

    const treeLabel = safeString(value.tree, SAFE_LABEL_PATTERN);
    if (treeLabel !== undefined) {
        out.tree = treeLabel;
    } else if (isPlainRecord(value.tree)) {
        const tree: Record<string, unknown> = {};
        const name = safeString(value.tree.name, SAFE_LABEL_PATTERN) ?? finiteNumber(value.tree.name);
        if (name !== undefined) tree.name = name;
        const version = safeString(value.tree.version, SAFE_LABEL_PATTERN) ?? finiteNumber(value.tree.version);
        if (version !== undefined) tree.version = version;
        if (Object.keys(tree).length > 0) out.tree = tree;
    }

    if (Array.isArray(value.predictions)) {
        const predictions: Record<string, unknown>[] = [];
        for (const item of value.predictions) {
            if (!isPlainRecord(item)) continue;
            const row: Record<string, unknown> = {};
            const hg = safeString(item.Hg, SAFE_LABEL_PATTERN);
            if (hg !== undefined) row.Hg = hg;
            const validMarkers = finiteNumber(item.Valid_markers)
                ?? safeString(item.Valid_markers, SAFE_INTEGER_STRING_PATTERN);
            if (validMarkers !== undefined) row.Valid_markers = validMarkers;
            if (Object.keys(row).length > 0) predictions.push(row);
        }
        if (predictions.length > 0) out.predictions = predictions;
    }

    if (isPlainRecord(value.reference_populations)) {
        const populations: Record<string, string[]> = {};
        for (const [key, entry] of Object.entries(value.reference_populations)) {
            if (!SAFE_POPULATION_KEY_PATTERN.test(key) || !Array.isArray(entry)) continue;
            const names = entry
                .map((item) => safeString(item, SAFE_LABEL_PATTERN))
                .filter((item): item is string => item !== undefined);
            if (names.length > 0) populations[key] = names;
        }
        if (Object.keys(populations).length > 0) out.reference_populations = populations;
    }

    if (Array.isArray(value.scores)) {
        const scores = value.scores
            .map(sanitizeRemoteScoreRow)
            .filter((item): item is Record<string, unknown> => Boolean(item));
        if (scores.length > 0) out.scores = scores;
    }
    const topScore = sanitizeRemoteScoreRow(value);
    if (topScore) Object.assign(out, topScore);

    if (Array.isArray(value.chromosomes)) {
        const chromosomes: Record<string, unknown>[] = [];
        for (const item of value.chromosomes) {
            if (!isPlainRecord(item)) continue;
            const name = safeString(item["Seq Name"], SAFE_LABEL_PATTERN);
            if (name === undefined) continue;
            const row: Record<string, unknown> = { "Seq Name": name };
            const mapped = finiteNumber(item["# Segs Map"])
                ?? safeString(item["# Segs Map"], SAFE_INTEGER_STRING_PATTERN);
            if (mapped !== undefined) row["# Segs Map"] = mapped;
            const depth = finiteNumber(item["Map ARD"])
                ?? safeString(item["Map ARD"], SAFE_DECIMAL_STRING_PATTERN);
            if (depth !== undefined) row["Map ARD"] = depth;
            const breadth = safeString(item["Breadth Coverage"], SAFE_PERCENT_STRING_PATTERN);
            if (breadth !== undefined) row["Breadth Coverage"] = breadth;
            chromosomes.push(row);
        }
        if (chromosomes.length > 0) out.chromosomes = chromosomes;
    }

    if (Array.isArray(value.calls)) {
        const calls: Record<string, unknown>[] = [];
        for (const item of value.calls) {
            if (!isPlainRecord(item)) continue;
            const marker = safeString(item.marker, SAFE_LABEL_PATTERN);
            const status = safeString(item.status, SAFE_TOKEN_PATTERN);
            if (marker === undefined || status === undefined) continue;
            const row: Record<string, unknown> = { marker, status };
            const callValue = finiteNumber(item.value) ?? safeString(item.value, SAFE_LABEL_PATTERN);
            if (callValue !== undefined) row.value = callValue;
            const support = finiteNumber(item.support) ?? safeString(item.support, SAFE_INTEGER_STRING_PATTERN);
            if (support !== undefined) row.support = support;
            if (typeof item.value_verified === "boolean") row.value_verified = item.value_verified;
            calls.push(row);
        }
        if (calls.length > 0) out.calls = calls;
    }

    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteResult(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};
    const command = safeString(value.command, SAFE_STAGE_PATTERN);
    if (command !== undefined) out.command = command;
    const status = safeString(value.status, SAFE_TOKEN_PATTERN);
    if (status !== undefined) out.status = status;
    const certification = safeString(value.certification, SAFE_TOKEN_PATTERN);
    if (certification !== undefined) out.certification = certification;
    const exitCode = finiteNumber(value.exit_code);
    if (exitCode !== undefined) out.exit_code = exitCode;
    if (Array.isArray(value.outputs)) {
        const outputs = value.outputs.map(sanitizeRemoteOutput).filter((item): item is Record<string, unknown> => Boolean(item));
        if (outputs.length > 0) out.outputs = outputs;
    }
    const metrics = sanitizeRemoteResultMetrics(value.metrics);
    if (metrics) out.metrics = metrics;
    if (Array.isArray(value.warnings)) {
        const warnings = value.warnings.map(sanitizeRemoteWarning).filter((item): item is Record<string, unknown> => Boolean(item));
        if (warnings.length > 0) out.warnings = warnings;
    }
    const err = sanitizeRemoteError(value.error);
    if (err) out.error = err;
    const details = sanitizeRemoteDetails(value.details);
    if (details) out.details = details;
    return out;
}

/** Projects a CLI job payload to an explicit remote-safe DTO with zero raw host filesystem paths. */
export function sanitizeRemoteJob(value: unknown): Record<string, unknown> {
    if (!isPlainRecord(value)) return {};
    const out: Record<string, unknown> = {};
    const op = safeString(value.op, SAFE_OP_PATTERN);
    if (op !== undefined) out.op = op;
    for (const key of ["id", "kind", "status", "lane", "recipe_selector", "rerun_of"] as const) {
        const token = safeString(value[key], SAFE_TOKEN_PATTERN);
        if (token !== undefined) out[key] = token;
    }
    for (const key of ["created", "started", "finished", "cancel_requested"] as const) {
        const ts = safeString(value[key], SAFE_TIMESTAMP_PATTERN);
        if (ts !== undefined) out[key] = ts;
    }
    for (const key of [
        "destructive", "review_download", "y_sex_override", "batch_member", "supports_step_resume",
    ] as const) {
        if (typeof value[key] === "boolean") out[key] = value[key];
    }
    for (const key of ["exit_code", "output_count", "warning_count"] as const) {
        const num = finiteNumber(value[key]);
        if (num !== undefined) out[key] = num;
    }
    const wc = sanitizeRemoteWorkingCopy(value.working_copy);
    if (wc) out.working_copy = wc;
    if (isPlainRecord(value.origin)) {
        const origin: Record<string, unknown> = {};
        const surface = safeString(value.origin.surface, SAFE_TOKEN_PATTERN);
        if (surface !== undefined) origin.surface = surface;
        const position = finiteNumber(value.origin.position);
        if (position !== undefined) origin.position = position;
        const total = finiteNumber(value.origin.total);
        if (total !== undefined) origin.total = total;
        if (Object.keys(origin).length > 0) out.origin = origin;
    }
    if (isPlainRecord(value.failure)) {
        const failure: Record<string, unknown> = {};
        const reason = safeString(value.failure.reason, SAFE_TOKEN_PATTERN);
        if (reason !== undefined) failure.reason = reason;
        if (Array.isArray(value.failure.tools)) {
            const tools = value.failure.tools
                .map((tool) => safeString(tool, SAFE_TOKEN_PATTERN))
                .filter((tool): tool is string => tool !== undefined);
            if (tools.length > 0) failure.tools = tools;
        }
        if (Object.keys(failure).length > 0) out.failure = failure;
    }
    if (isPlainRecord(value.queue)) {
        const queue: Record<string, unknown> = {};
        const position = finiteNumber(value.queue.position);
        if (position !== undefined) queue.position = position;
        const reason = safeString(value.queue.reason, SAFE_TOKEN_PATTERN);
        if (reason !== undefined) queue.reason = reason;
        const blockingJob = safeString(value.queue.blocking_job, SAFE_TOKEN_PATTERN);
        if (blockingJob !== undefined) queue.blocking_job = blockingJob;
        const eta = finiteNumber(value.queue.eta_s);
        if (eta !== undefined) queue.eta_s = eta;
        if (Object.keys(queue).length > 0) out.queue = queue;
    }
    if (isPlainRecord(value.reference_download)) {
        const code = safeString(value.reference_download.code, SAFE_TOKEN_PATTERN);
        // Keep only the reference code; never expose the host `library` directory path.
        if (code !== undefined) out.reference_download = { code };
    }
    const progress = sanitizeRemoteProgress(value.progress);
    if (progress) out.progress = progress;
    const err = sanitizeRemoteError(value.error);
    if (err) out.error = err;
    const result = sanitizeRemoteResult(value.result);
    if (result) out.result = result;
    return out;
}

/** Projects a CLI `GET /v1/jobs?detail=1` list to remote-safe job DTOs. */
export function sanitizeRemoteJobList(value: unknown): { jobs: Record<string, unknown>[] } {
    if (!isPlainRecord(value) || !Array.isArray(value.jobs)) return { jobs: [] };
    return { jobs: value.jobs.map((job) => sanitizeRemoteJob(job)) };
}

/** Projects a CLI SSE job event payload to a remote-safe event object. */
export function sanitizeRemoteJobEvent(value: unknown): Record<string, unknown> {
    if (!isPlainRecord(value)) return {};
    const out: Record<string, unknown> = { ...(sanitizeRemoteProgress(value) ?? {}) };
    const seq = finiteNumber(value.seq);
    if (seq !== undefined) out.seq = seq;
    const type = safeString(value.type, SAFE_TOKEN_PATTERN);
    if (type !== undefined) out.type = type;
    const time = safeString(value.time, SAFE_TIMESTAMP_PATTERN);
    if (time !== undefined) out.time = time;
    const status = safeString(value.status, SAFE_TOKEN_PATTERN);
    if (status !== undefined) out.status = status;
    return out;
}

/** Sanitizes a non-2xx upstream JSON error response for remote sessions. */
export function sanitizeRemoteErrorResponse(value: unknown): Record<string, unknown> {
    if (!isPlainRecord(value)) {
        return { error: { code: "error", message: REMOTE_REQUEST_ERROR_MESSAGE } };
    }
    if (isPlainRecord(value.error)) {
        const cleanError = sanitizeRemoteError(value.error, REMOTE_REQUEST_ERROR_MESSAGE);
        if (cleanError) return { error: cleanError };
    }
    return { error: { code: "error", message: REMOTE_REQUEST_ERROR_MESSAGE } };
}

/** Strips raw host paths from saved artifact reader payloads (`/variants`, `/report`) on remote sessions. */
export function sanitizeRemoteArtifactPayload(value: unknown): unknown {
    if (!isPlainRecord(value)) return value;
    const copy: Record<string, unknown> = { ...value };
    if (typeof copy.path === "string") {
        const name = basenameOnly(copy.path);
        if (name) copy.path = name;
        else delete copy.path;
    }
    if (isPlainRecord(copy.error)) {
        copy.error = sanitizeRemoteError(copy.error, REMOTE_REQUEST_ERROR_MESSAGE);
    }
    return copy;
}
