import { createHash, randomBytes, scrypt, timingSafeEqual } from "node:crypto";
import { chmod, stat } from "node:fs/promises";
import { defaultPolicy } from "../../../shared/policy.js";
import { writeFileAtomically } from "./atomic-file.js";
import { readOptionalFlatToml, readOptionalRawFlatToml, serializeConfigToml } from "./config-toml.js";
import { HttpError } from "./errors.js";
import { withSettingsFileLock } from "./settings-lock.js";

const authLimits = defaultPolicy().limits.auth;

export const MIN_REMOTE_PASSWORD_LENGTH = authLimits.min_remote_password_length;
export const MAX_REMOTE_PASSWORD_LENGTH = authLimits.max_remote_password_length;

const SCRYPT_LN = authLimits.scrypt_ln; // N = 32768 (OWASP-recommended interactive cost)
const SCRYPT_R = authLimits.scrypt_r;
const SCRYPT_P = authLimits.scrypt_p;
const SCRYPT_KEY_LENGTH = authLimits.scrypt_key_len;
const SCRYPT_SALT_LENGTH = authLimits.scrypt_salt_len;
const SCRYPT_HASH_PATTERN = /^scrypt\$ln=(\d{2}),r=(\d{1,2}),p=(\d)\$([A-Za-z0-9_-]{22,44})\$([A-Za-z0-9_-]{43,86})$/;

export interface RemoteAccessConfig {
    enabled: boolean;
    passwordHash?: string;
    remotePort?: number;
    allowedHosts?: string[];
}

function deriveScrypt(password: string, salt: Buffer, keyLength: number, n: number, r: number, p: number): Promise<Buffer> {
    const maxmem = Math.max(64 * 1024 * 1024, 256 * n * r);
    return new Promise((resolve, reject) => {
        scrypt(password, salt, keyLength, { N: n, r, p, maxmem }, (error, derivedKey) => {
            if (error) reject(error);
            else resolve(derivedKey);
        });
    });
}

function parseScryptHash(storedHash: string) {
    const match = SCRYPT_HASH_PATTERN.exec(storedHash);
    if (!match) return undefined;
    const ln = Number(match[1]);
    const r = Number(match[2]);
    const p = Number(match[3]);
    if (!Number.isSafeInteger(ln) || ln < 14 || ln > 18) return undefined;
    if (!Number.isSafeInteger(r) || r < 8 || r > 16) return undefined;
    if (!Number.isSafeInteger(p) || p < 1 || p > 4) return undefined;
    const salt = Buffer.from(match[4] ?? "", "base64url");
    const digest = Buffer.from(match[5] ?? "", "base64url");
    if (salt.length < 16 || salt.length > 32 || digest.length < 32 || digest.length > 64) return undefined;
    return { n: 1 << ln, r, p, salt, digest };
}

export function isValidPasswordHash(value: unknown): value is string {
    return typeof value === "string" && parseScryptHash(value) !== undefined;
}

export function validateRemotePassword(password: unknown): string {
    if (typeof password !== "string" || password.includes("\0")) {
        throw new HttpError(400, "Password must be a valid string.", "invalid_password_format");
    }
    if (password.length < MIN_REMOTE_PASSWORD_LENGTH) {
        throw new HttpError(
            400,
            `Password must be at least ${MIN_REMOTE_PASSWORD_LENGTH} characters.`,
            "password_too_short",
        );
    }
    if (password.length > MAX_REMOTE_PASSWORD_LENGTH) {
        throw new HttpError(
            400,
            `Password must be at most ${MAX_REMOTE_PASSWORD_LENGTH} characters.`,
            "password_too_long",
        );
    }
    return password;
}

export async function hashRemotePassword(password: string): Promise<string> {
    const validated = validateRemotePassword(password);
    const salt = randomBytes(SCRYPT_SALT_LENGTH);
    const derived = await deriveScrypt(validated, salt, SCRYPT_KEY_LENGTH, 1 << SCRYPT_LN, SCRYPT_R, SCRYPT_P);
    return `scrypt$ln=${SCRYPT_LN},r=${SCRYPT_R},p=${SCRYPT_P}$${salt.toString("base64url")}$${derived.toString("base64url")}`;
}

export async function verifyRemotePassword(password: string, storedHash: string): Promise<boolean> {
    if (typeof password !== "string" || password.length === 0 || password.length > MAX_REMOTE_PASSWORD_LENGTH || password.includes("\0")) {
        return false;
    }
    const parsed = parseScryptHash(storedHash);
    if (!parsed) return false;
    try {
        const derived = await deriveScrypt(password, parsed.salt, parsed.digest.length, parsed.n, parsed.r, parsed.p);
        return derived.length === parsed.digest.length && timingSafeEqual(derived, parsed.digest);
    } catch {
        return false;
    }
}

export function passwordFingerprint(passwordHash: string): string {
    return createHash("sha256").update(passwordHash).digest("hex");
}

function plainTable(value: unknown): Record<string, unknown> | undefined {
    if (value === null || typeof value !== "object") return undefined;
    const proto: unknown = Object.getPrototypeOf(value);
    return proto === null || proto === Object.prototype ? Object.fromEntries(Object.entries(value)) : undefined;
}

function parseConfiguredAllowedHosts(value: unknown): string[] | undefined {
    const items = typeof value === "string" ? [value] : Array.isArray(value) ? value : [];
    const cleaned = items
        .filter((item): item is string => typeof item === "string")
        .map((item) => item.trim())
        .filter((item) => item.length > 0 && !item.includes("*") && !/[\s/]/.test(item));
    return cleaned.length > 0 ? cleaned : undefined;
}

export async function readRemoteAccessConfig(configFilePath: string): Promise<RemoteAccessConfig> {
    const values = await readOptionalFlatToml(configFilePath).catch(() => null);
    const serverTable = plainTable(values?.server);
    const rawPort = serverTable?.remote_port;
    const remotePort = typeof rawPort === "number" && Number.isInteger(rawPort) && rawPort >= 1 && rawPort <= 65535
        ? rawPort
        : undefined;
    const allowedHosts = parseConfiguredAllowedHosts(serverTable?.allowed_hosts);
    const shared = {
        ...(remotePort !== undefined ? { remotePort } : {}),
        ...(allowedHosts !== undefined ? { allowedHosts } : {}),
    };
    const table = plainTable(values?.remote_access);
    if (table?.enabled === true && isValidPasswordHash(table.password_hash)) {
        return { enabled: true, passwordHash: table.password_hash, ...shared };
    }
    return { enabled: false, ...shared };
}

const CREDENTIAL_CONFIG_MODE = Number.parseInt(authLimits.credential_file_mode_octal, 8);

export async function writeRemoteAccessConfig(
    configFilePath: string,
    next: { enabled: true; passwordHash: string } | { enabled: false },
    checkTarget?: (target: string) => Promise<void>,
): Promise<void> {
    await withSettingsFileLock(configFilePath, async (target) => {
        await checkTarget?.(target);
        const existing = await readOptionalRawFlatToml(target) ?? {};
        const updatedTable = next.enabled
            ? { enabled: true, password_hash: next.passwordHash }
            : { enabled: false };
        if (next.enabled && process.platform !== "win32") {
            const existingMode = await stat(target).then((info) => info.mode & 0o7777, () => undefined);
            if (existingMode !== undefined && (existingMode & 0o077) !== 0) {
                await chmod(target, CREDENTIAL_CONFIG_MODE);
            }
        }
        await writeFileAtomically(
            target,
            serializeConfigToml({ ...existing, remote_access: updatedTable }),
            next.enabled ? { mode: CREDENTIAL_CONFIG_MODE } : undefined,
        );
    });
}
