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

const REDACTED_PATH = "[redacted path]";
const REMOTE_PATH_KEY_PATTERN = /(?:^|_)(?:path|paths|dir|directory|folder|folders|root|roots|file|files|filename|source|sources|target|targets|input|inputs|output|outputs|outdir|library|manifest|index|indexes|workspace|working_dir|location|command|argv|url|uri|href)$/i;
const REMOTE_OMITTED_DETAIL_KEYS = new Set(["removal", "verification", "provenance", "resources"]);

function isPlainRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Replaces raw host filesystem paths (POSIX, Windows drive, UNC, file://, ~/) embedded in freeform text. */
export function redactHostPaths(text: string): string {
    return text
        .replace(/file:\/\/[^\s"'`,;)\]}<>]+/gi, REDACTED_PATH)
        .replace(/(["'])(?:\\\\[?.]\\)?[A-Za-z]:[\\/][^"'\r\n]+?\1/g, `$1${REDACTED_PATH}$1`)
        .replace(/(["'])\\\\[A-Za-z0-9._-]+\\[^"'\r\n]+?\1/g, `$1${REDACTED_PATH}$1`)
        .replace(/(["'])\/(?:[^"'/\r\n]+\/)+[^"'\r\n]*\1/g, `$1${REDACTED_PATH}$1`)
        .replace(/\\\\[?.]\\[^\s"'`,;)\]}<>|]+/g, REDACTED_PATH)
        .replace(/\\\\[A-Za-z0-9._-]+\\[^\s"'`,;)\]}<>|]+/g, REDACTED_PATH)
        .replace(/(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s"'`,;)\]}<>|]*/g, REDACTED_PATH)
        .replace(/(?<![A-Za-z0-9_.:-])\/(?:[A-Za-z0-9._@+-]+\/)+[A-Za-z0-9._@+-]*/g, REDACTED_PATH)
        .replace(/(?<![A-Za-z0-9_.-])~\/[^\s"'`,;)\]}<>]+/g, REDACTED_PATH);
}

function basenameOnly(raw: unknown): string | undefined {
    if (typeof raw !== "string") return undefined;
    const segments = raw.split(/[\\/]+/).filter(Boolean);
    const last = segments.at(-1);
    if (!last || last === "." || last === ".." || /^[A-Za-z]:$/.test(last)) return undefined;
    return last;
}

function sanitizeRemoteWorkingCopy(value: unknown): Record<string, number> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, number> = {};
    if (typeof value.bytes === "number" && Number.isFinite(value.bytes)) out.bytes = value.bytes;
    if (typeof value.idle_hours === "number" && Number.isFinite(value.idle_hours)) out.idle_hours = value.idle_hours;
    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteProgress(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};
    for (const key of ["stage", "step", "step_status", "fraction_scope"] as const) {
        if (typeof value[key] === "string") out[key] = redactHostPaths(value[key]);
    }
    for (const key of ["fraction", "bytes_done", "bytes_total", "eta_s"] as const) {
        if (typeof value[key] === "number" && Number.isFinite(value[key])) out[key] = value[key];
    }
    if (typeof value.message === "string") out.message = redactHostPaths(value.message);
    const wc = sanitizeRemoteWorkingCopy(value.working_copy);
    if (wc) out.working_copy = wc;
    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteError(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};
    if (typeof value.kind === "string") out.kind = value.kind;
    if (typeof value.code === "string" || value.code === null) out.code = value.code;
    if (typeof value.message === "string") out.message = redactHostPaths(value.message);
    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteScalars(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};
    for (const [key, entry] of Object.entries(value)) {
        if (REMOTE_PATH_KEY_PATTERN.test(key)) continue;
        if (typeof entry === "number" || typeof entry === "boolean" || entry === null) {
            out[key] = entry;
        } else if (typeof entry === "string") {
            out[key] = redactHostPaths(entry);
        }
    }
    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteOutput(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const name = basenameOnly(value.path);
    if (!name) return undefined;
    const out: Record<string, unknown> = { path: name };
    for (const key of ["kind", "role", "mtime"] as const) {
        if (typeof value[key] === "string") out[key] = value[key];
    }
    if (typeof value.label === "string") out.label = redactHostPaths(value.label);
    if (typeof value.exists === "boolean") out.exists = value.exists;
    if (typeof value.size_bytes === "number" && Number.isFinite(value.size_bytes)) out.size_bytes = value.size_bytes;
    const metrics = sanitizeRemoteScalars(value.metrics);
    if (metrics) out.metrics = metrics;
    return out;
}

function sanitizeRemoteWarning(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};
    if (typeof value.code === "string") out.code = value.code;
    if (typeof value.kind === "string") out.kind = value.kind;
    if (typeof value.message === "string") out.message = redactHostPaths(value.message);
    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteDetailValue(value: unknown, depth: number): unknown {
    if (depth > 6) return undefined;
    if (value === null || typeof value === "boolean") return value;
    if (typeof value === "number") return Number.isFinite(value) ? value : undefined;
    if (typeof value === "string") return redactHostPaths(value);
    if (Array.isArray(value)) {
        return value
            .map((item) => sanitizeRemoteDetailValue(item, depth + 1))
            .filter((item) => item !== undefined);
    }
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};
    for (const [key, entry] of Object.entries(value)) {
        if (REMOTE_PATH_KEY_PATTERN.test(key) || REMOTE_OMITTED_DETAIL_KEYS.has(key)) continue;
        const clean = sanitizeRemoteDetailValue(entry, depth + 1);
        if (clean !== undefined) out[key] = clean;
    }
    return Object.keys(out).length > 0 ? out : undefined;
}

function sanitizeRemoteResult(value: unknown): Record<string, unknown> | undefined {
    if (!isPlainRecord(value)) return undefined;
    const out: Record<string, unknown> = {};
    for (const key of ["command", "status", "certification"] as const) {
        if (typeof value[key] === "string") out[key] = value[key];
    }
    if (typeof value.exit_code === "number" && Number.isFinite(value.exit_code)) out.exit_code = value.exit_code;
    if (Array.isArray(value.outputs)) {
        const outputs = value.outputs.map(sanitizeRemoteOutput).filter((item): item is Record<string, unknown> => Boolean(item));
        if (outputs.length > 0) out.outputs = outputs;
    }
    const metrics = sanitizeRemoteScalars(value.metrics);
    if (metrics) out.metrics = metrics;
    if (Array.isArray(value.warnings)) {
        const warnings = value.warnings.map(sanitizeRemoteWarning).filter((item): item is Record<string, unknown> => Boolean(item));
        if (warnings.length > 0) out.warnings = warnings;
    }
    const err = sanitizeRemoteError(value.error);
    if (err) out.error = err;
    const details = sanitizeRemoteDetailValue(value.details, 0);
    if (isPlainRecord(details)) out.details = details;
    return out;
}

/** Projects a CLI job payload to an explicit remote-safe DTO with zero raw host filesystem paths. */
export function sanitizeRemoteJob(value: unknown): Record<string, unknown> {
    if (!isPlainRecord(value)) return {};
    const out: Record<string, unknown> = {};
    for (const key of [
        "id", "op", "kind", "status", "lane", "created", "started", "finished",
        "cancel_requested", "recipe_selector", "rerun_of",
    ] as const) {
        if (typeof value[key] === "string") out[key] = value[key];
    }
    for (const key of [
        "destructive", "review_download", "y_sex_override", "batch_member", "supports_step_resume",
    ] as const) {
        if (typeof value[key] === "boolean") out[key] = value[key];
    }
    for (const key of ["exit_code", "output_count", "warning_count"] as const) {
        if (typeof value[key] === "number" && Number.isFinite(value[key])) out[key] = value[key];
    }
    const wc = sanitizeRemoteWorkingCopy(value.working_copy);
    if (wc) out.working_copy = wc;
    if (isPlainRecord(value.origin)) {
        const origin: Record<string, unknown> = {};
        if (typeof value.origin.surface === "string") origin.surface = value.origin.surface;
        if (typeof value.origin.position === "number" && Number.isFinite(value.origin.position)) origin.position = value.origin.position;
        if (typeof value.origin.total === "number" && Number.isFinite(value.origin.total)) origin.total = value.origin.total;
        if (Object.keys(origin).length > 0) out.origin = origin;
    }
    if (isPlainRecord(value.failure)) {
        const failure: Record<string, unknown> = {};
        if (typeof value.failure.reason === "string") failure.reason = value.failure.reason;
        if (Array.isArray(value.failure.tools)) {
            const tools = value.failure.tools
                .filter((tool): tool is string => typeof tool === "string")
                .map((tool) => redactHostPaths(tool));
            if (tools.length > 0) failure.tools = tools;
        }
        if (Object.keys(failure).length > 0) out.failure = failure;
    }
    if (isPlainRecord(value.queue)) {
        const queue: Record<string, unknown> = {};
        if (typeof value.queue.position === "number" && Number.isFinite(value.queue.position)) queue.position = value.queue.position;
        if (typeof value.queue.reason === "string") queue.reason = value.queue.reason;
        if (typeof value.queue.blocking_job === "string") queue.blocking_job = value.queue.blocking_job;
        if (typeof value.queue.eta_s === "number" && Number.isFinite(value.queue.eta_s)) queue.eta_s = value.queue.eta_s;
        if (Object.keys(queue).length > 0) out.queue = queue;
    }
    if (isPlainRecord(value.reference_download) && typeof value.reference_download.code === "string") {
        // Keep only the reference code; never expose the host `library` directory path.
        out.reference_download = { code: value.reference_download.code };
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
    if (typeof value.seq === "number" && Number.isFinite(value.seq)) out.seq = value.seq;
    if (typeof value.type === "string") out.type = value.type;
    if (typeof value.time === "string") out.time = value.time;
    if (typeof value.status === "string") out.status = value.status;
    return out;
}

/** Sanitizes a non-2xx upstream JSON error response for remote sessions. */
export function sanitizeRemoteErrorResponse(value: unknown): Record<string, unknown> {
    if (!isPlainRecord(value)) return { error: { code: "error", message: "Request failed." } };
    if (isPlainRecord(value.error)) {
        const cleanError = sanitizeRemoteError(value.error);
        if (cleanError) return { error: cleanError };
    }
    return { error: { code: "error", message: "Request failed." } };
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
        copy.error = sanitizeRemoteError(copy.error);
    }
    return copy;
}
