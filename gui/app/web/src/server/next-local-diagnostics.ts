import path from "node:path";
import { HttpError } from "./errors.js";
import { bundleEnvironment } from "./paths.js";
import { resolvePlatformScriptPath } from "./platform-scripts.js";
import type { RequestHandlerContext } from "./routes/context.js";

/** Run only fixed, local diagnostics through the bundle's existing no-install runtime. */
export async function localDiagnosticJSON(context: RequestHandlerContext, script: string, args: string[]) {
    const root = context.bundleRoot;
    const executable = await resolvePlatformScriptPath(path.join(root, "scripts", script), root);
    try {
        const result = await context.runProcess(executable, args, {
            cwd: root, env: { ...process.env, ...bundleEnvironment(root) },
            timeoutMs: 30_000, maxOutputBytes: 512 * 1024,
        });
        if (result.exitCode === 0) return JSON.parse(result.stdout) as unknown;
    }
    catch {
        // Raw command errors can include private paths and must not reach the report UI.
    }
    throw new HttpError(503, "localDiagnosticUnavailable");
}
