import { execFile } from "node:child_process";
import type { Stats } from "node:fs";
import { lstat, mkdir, realpath } from "node:fs/promises";
import { homedir } from "node:os";
import path from "node:path";
import { promisify } from "node:util";
import { errnoCode } from "./errors.js";
import { appSupportDirectory } from "./paths.js";

export function defaultBundleCache(): string {
    if (process.platform === "win32") return path.join(appSupportDirectory(), "BundleArchiveCache");
    if (process.platform === "darwin") return path.join(homedir(), "Library", "Caches", "wgsextract-gui-bundles");
    // Keep executable bundles out of existing XDG directories that may be group-writable.
    return path.join(homedir(), ".wgsextract-gui-bundle-cache");
}

export async function pathInfo(filePath: string): Promise<Stats | undefined> {
    try {
        return await lstat(filePath);
    }
    catch (error) {
        if (errnoCode(error) !== "ENOENT") throw error;
    }
}

export function assertPrivateDirectory(directory: string, info: Stats) {
    assertRealDirectory(directory, info);
    const uid = process.geteuid?.();
    if (uid !== undefined && (info.uid !== uid || (info.mode & 0o777) !== 0o700)) {
        throw new Error(`Bundle cache directory is not private or has an untrusted owner: ${directory}`);
    }
}

export async function prepareBundleCache(cacheRoot: string, key: string, maxCachedEntries: number): Promise<{ cache: string; destination: string }> {
    const root = path.resolve(cacheRoot);
    const parent = await prepareParent(path.dirname(root), process.geteuid?.());
    const cache = path.join(parent.directory, path.basename(root));
    const destination = path.join(cache, key);
    if (process.platform === "win32") {
        const cacheInfo = await pathInfo(cache);
        if (cacheInfo) assertRealDirectory(cache, cacheInfo);
        const existing = await pathInfo(destination);
        if (existing) assertRealDirectory(destination, existing);
        await verifyWindowsCacheAccess(cache, existing ? destination : undefined, maxCachedEntries);
    }
    else {
        assertPrivateDirectory(cache, await getOrCreateDirectory(cache));
        if (process.platform === "darwin") await verifyMacCacheAccess(cache);
    }
    return { cache, destination };
}

function cacheAncestors(cache: string): string[] {
    const folders = [];
    for (let folder = cache; path.dirname(folder) !== folder;) {
        folder = path.dirname(folder);
        folders.unshift(folder);
    }
    return folders;
}

async function verifyMacCacheAccess(cache: string): Promise<void> {
    // Darwin ACLs can grant access in addition to the POSIX mode bits.
    const { stdout } = await promisify(execFile)("/bin/ls", ["-dlebn", ...cacheAncestors(cache), cache], {
        env: { ...process.env, LC_ALL: "C" },
    });
    if (/^\s+\d+:.*\ballow\b/m.test(stdout)) {
        throw new Error(`Bundle cache directory or an ancestor has an extended ACL grant: ${cache}`);
    }
}

async function getOrCreateDirectory(directory: string): Promise<Stats> {
    const info = await pathInfo(directory);
    if (info) return info;
    try {
        await mkdir(directory, { mode: 0o700 });
    }
    catch (error) {
        if (errnoCode(error) !== "EEXIST") throw error;
    }
    return lstat(directory);
}

function assertRealDirectory(directory: string, info: Stats) {
    if (!info.isDirectory()) {
        throw new Error(`Bundle cache directory must be a real directory: ${directory}`);
    }
}

async function prepareParent(directory: string, uid: number | undefined): Promise<{ directory: string; privateAncestor: boolean }> {
    const parentPath = path.dirname(directory);
    const parent = parentPath === directory ? undefined : await prepareParent(parentPath, uid);
    const resolved = parent ? path.join(parent.directory, path.basename(directory)) : directory;
    const info = await getOrCreateDirectory(resolved);
    if (uid !== undefined && info.uid !== uid && info.uid !== 0) {
        throw new Error(`Bundle cache directory has an untrusted ancestor owner: ${resolved}`);
    }
    if (info.isSymbolicLink()) {
        return prepareParent(await realpath(resolved), uid);
    }
    assertRealDirectory(resolved, info);
    const privateAncestor = parent?.privateAncestor ?? false;
    if (uid !== undefined && !privateAncestor && (info.mode & 0o022) !== 0 && (info.mode & 0o1000) === 0) {
        throw new Error(`Bundle cache directory has a writable ancestor: ${resolved}`);
    }
    return { directory: resolved, privateAncestor: privateAncestor || (info.uid === uid && (info.mode & 0o077) === 0) };
}

// Node does not expose Windows ownership or ACLs. Pass paths as data, not PowerShell source.
const CHECK_WINDOWS_ACLS = `
$ErrorActionPreference = 'Stop'
$request = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::In.ReadToEnd())) | ConvertFrom-Json
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$trusted = @($sid, 'S-1-5-18', 'S-1-5-32-544')
$trustedAncestorOwners = $trusted + 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
$replaceDirectory = [int]('Delete, DeleteSubdirectoriesAndFiles, ChangePermissions, TakeOwnership, WriteAttributes, WriteExtendedAttributes' -as [Security.AccessControl.FileSystemRights]) -bor 0x50000000
$inheritOnly = [Security.AccessControl.PropagationFlags]::InheritOnly
function Assert-SafeAccess($item, $owners, $private) {
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Bundle cache contains a reparse point: $($item.FullName)"
    }
    $acl = if ($item.PSIsContainer) { [IO.Directory]::GetAccessControl($item.FullName) } else { [IO.File]::GetAccessControl($item.FullName) }
    $descriptor = [Security.AccessControl.RawSecurityDescriptor]::new($acl.GetSecurityDescriptorBinaryForm(), 0)
    if ($null -eq $descriptor.DiscretionaryAcl) {
        throw "Bundle cache directory or file has no access restrictions: $($item.FullName)"
    }
    $owner = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
    if ($owner -notin $owners) {
        throw "Bundle cache directory or file has an untrusted owner: $($item.FullName)"
    }
    foreach ($rule in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        $who = $rule.IdentityReference.Value
        if ($rule.AccessControlType -ne 'Allow' -or $who -in $trusted) { continue }
        if ($private -and $who -eq 'S-1-3-0' -and ($rule.PropagationFlags -band $inheritOnly)) { continue }
        if ($private -or (($rule.FileSystemRights -band $replaceDirectory) -and -not ($rule.PropagationFlags -band $inheritOnly))) {
            throw "Bundle cache directory or file has an untrusted access rule: $($item.FullName)"
        }
    }
}
foreach ($entry in $request.paths) {
    if ($entry.create -and -not (Test-Path -LiteralPath $entry.path)) {
        $security = [Security.AccessControl.DirectorySecurity]::new()
        $security.SetAccessRuleProtection($true, $false)
        $security.SetOwner([Security.Principal.SecurityIdentifier]::new($sid))
        foreach ($principal in ($trusted | Select-Object -Unique)) {
            $rule = [Security.AccessControl.FileSystemAccessRule]::new(
                [Security.Principal.SecurityIdentifier]::new($principal), 'FullControl',
                'ContainerInherit, ObjectInherit', 'None', 'Allow')
            $security.AddAccessRule($rule)
        }
        $null = [IO.Directory]::CreateDirectory($entry.path, $security)
    }
    $item = Get-Item -LiteralPath $entry.path -Force
    if (-not $item.PSIsContainer) {
        throw "Bundle cache directory must be a real directory: $($entry.path)"
    }
    $owners = if ($entry.create) { @($sid) } elseif ($entry.private) { $trusted } else { $trustedAncestorOwners }
    Assert-SafeAccess $item $owners $entry.private
}
if ($request.destination) {
    $pending = [Collections.Generic.Queue[string]]::new()
    $count = 0
    $pending.Enqueue($request.destination)
    while ($pending.Count) {
        Get-ChildItem -LiteralPath ($pending.Dequeue()) -Force | ForEach-Object {
            if (++$count -gt $request.maxEntries) {
                throw 'Bundle cache directory contains too many entries.'
            }
            Assert-SafeAccess $_ $trusted $true
            if ($_.PSIsContainer) { $pending.Enqueue($_.FullName) }
        }
    }
}
`;

// A PSModulePath inherited from PowerShell 7 makes Windows PowerShell 5.1 load incompatible modules.
function windowsPowerShellEnvironment(): NodeJS.ProcessEnv {
    return Object.fromEntries(Object.entries(process.env).filter(([key]) => key.toLowerCase() !== "psmodulepath"));
}

async function verifyWindowsCacheAccess(cache: string, destination: string | undefined, maxEntries: number): Promise<void> {
    const paths = cacheAncestors(cache).map((folder) => ({ path: folder, private: false, create: false }));
    paths.push({ path: cache, private: true, create: true });
    if (destination) paths.push({ path: destination, private: true, create: false });
    const powerShell = path.join(process.env.SystemRoot ?? "C:\\Windows", "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
    const command = Buffer.from(CHECK_WINDOWS_ACLS, "utf16le").toString("base64");
    const input = Buffer.from(JSON.stringify({ paths, destination, maxEntries })).toString("base64");
    await new Promise<void>((resolve, reject) => {
        const child = execFile(powerShell, ["-NoProfile", "-NonInteractive", "-EncodedCommand", command], { env: windowsPowerShellEnvironment(), windowsHide: true },
            (error, _stdout, stderr) => {
                if (error) reject(new Error(`Could not verify bundle cache directory permissions: ${stderr.trim() || error.message}`));
                else resolve();
            });
        child.stdin?.on("error", reject);
        child.stdin?.end(input);
    });
}
