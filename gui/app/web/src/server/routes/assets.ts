import type { IncomingMessage, ServerResponse } from "node:http";
import path from "node:path";
import { serveBundleFavicon, serveBundleFile } from "../assets.js";
import { HttpError } from "../errors.js";
import { contentType, fileInfo, serveIndex, staticFile } from "../http.js";
import { distModulePath } from "../paths.js";
import { contentSecurityPolicy, isTrustedDesktopRequest } from "../request-guard.js";
import type { RequestHandlerContext } from "./context.js";
import { savedAppUI } from "../ui-preference.js";

type RouteHandler = (response: ServerResponse, headOnly: boolean) => Promise<void>;

export function assetRoutes(context: RequestHandlerContext) {
    const devReloadId = context.enableDevReload ? context.devReloadId : undefined;
    const nextRoot = context.distRoot ? path.join(context.distRoot, "next") : undefined;
    const nextIndex = nextRoot && path.join(nextRoot, "index.html");
    const hasNextIndex = async () => Boolean(nextIndex && context.manifest?.id === "wgs-extract" && (await fileInfo(nextIndex))?.isFile());
    const classic: RouteHandler = (response, headOnly) => serveIndex(path.join(context.webRoot, "index.html"), indexToken(context), response, headOnly, devReloadId);
    const viewer = (response: ServerResponse, headOnly: boolean, token?: string) => {
        // CRAM's bundled decoder uses WASM; network access stays same-origin only.
        response.setHeader("content-security-policy", contentSecurityPolicy
            .replace("script-src 'self'", "script-src 'self' 'wasm-unsafe-eval'")
            .replace("frame-ancestors 'none'", "frame-ancestors 'self'")
            .replace(/connect-src[^;]+/, "connect-src 'self'"));
        return serveIndex(path.join(context.distRoot, "web", "viewer.html"), token, response, headOnly);
    };
    const staticRoutes: Record<string, RouteHandler> = {
        "/": async (response, headOnly) => {
            if (await hasNextIndex() && (context.uiOverride ?? await savedAppUI()) === "next") {
                response.writeHead(302, { location: "/next/", "cache-control": "no-store" });
                response.end();
            } else {
                await classic(response, headOnly);
            }
        },
        "/classic/": classic,
        "/index.html": classic,
        "/favicon.ico": (response, headOnly) => serveBundleFavicon(response, headOnly, context.bundleRoot),
        "/client/app.js": (response, headOnly) => staticFile(path.join(context.distRoot, "web", "src", "client", "app.js"), "text/javascript; charset=utf-8", response, headOnly),
        "/styles.css": (response, headOnly) => staticFile(path.join(context.webRoot, "styles.css"), "text/css; charset=utf-8", response, headOnly),
        "/viewer": (response, headOnly) => viewer(response, headOnly, indexToken(context)),
        "/viewer/context": (response, headOnly) => viewer(response, headOnly),
        "/viewer.css": (response, headOnly) => staticFile(path.join(context.distRoot, "web", "viewer.css"), "text/css; charset=utf-8", response, headOnly),
    };

    return async (url: URL, request: IncomingMessage, response: ServerResponse, headOnly: boolean, remoteAccessEnabled = false) => {
        const trustedDesktop = isTrustedDesktopRequest(request);
        if (nextRoot && context.manifest?.id === "wgs-extract" && url.pathname.startsWith("/next/assets/")) {
            if (!trustedDesktop && !remoteAccessEnabled) {
                throw new HttpError(403, "Remote access is turned off.", "remote_access_disabled");
            }
            const nextAsset = /^\/next\/assets\/([A-Za-z0-9._-]+\.(?:js|css|svg))$/.exec(url.pathname)?.[1];
            if (!nextAsset) return false;
            const file = path.join(nextRoot, "assets", nextAsset);
            await staticFile(file, file.endsWith(".js") ? "text/javascript; charset=utf-8" : contentType(file), response, headOnly);
            return true;
        }
        if ((url.pathname === "/next" || url.pathname.startsWith("/next/")) && await hasNextIndex()) {
            if (trustedDesktop) {
                await serveIndex(nextIndex!, indexToken(context), response, headOnly);
                return true;
            }
            if (!remoteAccessEnabled) {
                throw new HttpError(403, "Remote access is turned off.", "remote_access_disabled");
            }
            // Non-desktop clients never receive the desktop API token.
            await serveIndex(nextIndex!, undefined, response, headOnly, undefined, true);
            return true;
        }
        if (url.pathname === "/sign-in") {
            if (trustedDesktop) {
                response.writeHead(302, { location: "/", "cache-control": "no-store" });
                response.end();
                return true;
            }
            if (!remoteAccessEnabled) {
                throw new HttpError(403, "Remote access is turned off.", "remote_access_disabled");
            }
            if (await hasNextIndex()) {
                await serveIndex(nextIndex!, undefined, response, headOnly, undefined, true);
                return true;
            }
            return false;
        }
        if (url.pathname === "/favicon.ico") {
            if (!trustedDesktop && !remoteAccessEnabled) {
                throw new HttpError(403, "Remote access is turned off.", "remote_access_disabled");
            }
            await serveBundleFavicon(response, headOnly, context.bundleRoot);
            return true;
        }
        if (!trustedDesktop) {
            if (url.pathname === "/") {
                if (remoteAccessEnabled && await hasNextIndex()) {
                    response.writeHead(302, { location: "/next/", "cache-control": "no-store" });
                    response.end();
                    return true;
                }
                throw new HttpError(403, "Remote access is turned off.", "remote_access_disabled");
            }
            // Pages and assets carrying the desktop token or desktop-only UI are refused to non-desktop clients.
            if (staticRoutes[url.pathname] || url.pathname === "/dev/reload" || url.pathname === "/bundle-file" ||
                webuiVendorAssetPath(url.pathname, context.webRoot) || distModulePath(url.pathname, context.distRoot)) {
                throw new HttpError(403, "This page is only available on this computer.", "desktop_only");
            }
            return false;
        }
        const staticRoute = staticRoutes[url.pathname];
        if (staticRoute) {
            await staticRoute(response, headOnly);
            return true;
        }
        if (url.pathname === "/dev/reload" && context.enableDevReload) {
            context.addDevReloadClient(response);
            return true;
        }
        if (url.pathname === "/bundle-file") {
            await serveBundleFile(response, url.searchParams.get("path") ?? "", context.bundleRoot, headOnly);
            return true;
        }
        const assetPath = webuiVendorAssetPath(url.pathname, context.webRoot) ?? distModulePath(url.pathname, context.distRoot);
        if (assetPath) {
            await staticFile(assetPath, assetPath.endsWith(".js") ? "text/javascript; charset=utf-8" : contentType(assetPath), response, headOnly);
            return true;
        }
        return false;
    };
}

function indexToken(context: RequestHandlerContext) {
    return context.apiTokenInjectedByLauncher ? undefined : context.apiToken;
}

function webuiVendorAssetPath(pathname: string, webRoot: string) {
    const prefix = pathname.startsWith("/vendor/igv/") ? "/vendor/igv/" : "/vendor/bootstrap-icons/";
    if (!pathname.startsWith(prefix)) {
        return undefined;
    }
    const vendorRoot = path.resolve(webRoot, prefix.slice(1));
    const filePath = path.resolve(vendorRoot, pathname.slice(prefix.length));
    return filePath.startsWith(`${vendorRoot}${path.sep}`) ? filePath : undefined;
}
