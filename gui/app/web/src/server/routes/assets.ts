import type { ServerResponse } from "node:http";
import path from "node:path";
import { serveBundleFavicon, serveBundleFile } from "../assets.js";
import { contentType, fileInfo, serveIndex, staticFile } from "../http.js";
import { distModulePath } from "../paths.js";
import { contentSecurityPolicy } from "../request-guard.js";
import type { RequestHandlerContext } from "./context.js";
import { savedAppUI } from "../ui-preference.js";

type RouteHandler = (response: ServerResponse, headOnly: boolean) => Promise<void>;

export function assetRoutes(context: RequestHandlerContext) {
    const devReloadId = context.enableDevReload ? context.devReloadId : undefined;
    const nextRoot = context.distRoot ? path.join(context.distRoot, "next") : undefined;
    const nextIndex = nextRoot && path.join(nextRoot, "index.html");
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
            if (nextIndex && context.manifest?.id === "wgs-extract" && (await fileInfo(nextIndex))?.isFile() && (context.uiOverride ?? await savedAppUI()) === "next") {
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

    return async (url: URL, response: ServerResponse, headOnly: boolean) => {
        if (nextRoot && context.manifest?.id === "wgs-extract" && url.pathname.startsWith("/next/assets/")) {
            const nextAsset = /^\/next\/assets\/([A-Za-z0-9._-]+\.(?:js|css|svg))$/.exec(url.pathname)?.[1];
            if (!nextAsset) return false;
            const file = path.join(nextRoot, "assets", nextAsset);
            await staticFile(file, file.endsWith(".js") ? "text/javascript; charset=utf-8" : contentType(file), response, headOnly);
            return true;
        }
        if (
            nextIndex &&
            context.manifest?.id === "wgs-extract" &&
            (url.pathname === "/next" || url.pathname.startsWith("/next/")) &&
            (await fileInfo(nextIndex))?.isFile()
        ) {
            await serveIndex(nextIndex, indexToken(context), response, headOnly);
            return true;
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
