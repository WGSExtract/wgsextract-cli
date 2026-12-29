type InstallResult = { ok: boolean; error?: string; disposed?: boolean };
const pendingInstalls = new Set<() => void>();

export function disposeViewerInstalls(): void {
    for (const cancel of pendingInstalls) cancel();
}

export function requestViewerInstall(resource: string, build: string, startError: string): Promise<InstallResult> {
    if (window.parent === window) return Promise.resolve({ ok: false, error: startError });
    const requestID = `viewer-install-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    return new Promise((resolve) => {
        const finish = (result: InstallResult) => {
            clearTimeout(timer);
            window.removeEventListener("message", onMessage);
            window.removeEventListener("pagehide", cancel);
            pendingInstalls.delete(cancel);
            resolve(result);
        };
        const cancel = () => finish({ ok: false, disposed: true });
        const onMessage = (event: MessageEvent) => {
            if (event.origin !== location.origin || event.source !== window.parent || event.data?.requestID !== requestID) return;
            if (event.data.type === "genomeViewerInstallAccepted") {
                // Downloads have no deadline once the parent takes responsibility.
                clearTimeout(timer);
            } else if (event.data.type === "genomeViewerInstallResult") {
                const res = event.data.result as { ok?: boolean; error?: string } | undefined;
                finish({ ok: Boolean(res?.ok), ...(typeof res?.error === "string" ? { error: res.error } : {}) });
            }
        };
        const timer = setTimeout(() => finish({ ok: false, error: startError }), 15_000);
        pendingInstalls.add(cancel);
        window.addEventListener("message", onMessage);
        window.addEventListener("pagehide", cancel, { once: true });
        window.parent.postMessage({ type: "genomeViewerInstallResource", requestID, resource, build }, location.origin);
    });
}
