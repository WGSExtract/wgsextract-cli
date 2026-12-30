import { holdLocalWork } from "./local-work.ts";
import { desktopRequest } from "../desktop-api.ts";
import { networkAllowed } from "../../../app/shared/network-settings.ts";
import type { DesktopSettings, Network } from "./api.ts";
import { setupLabel } from "./setup-labels.ts";

export const installAllowed = (network: Network | undefined) => !!network && networkAllowed(network, "external");
export const startupSetupAllowed = (network: Network | undefined) =>
  !!network && networkAllowed(network, "startup-setup");
export type SetupStep = { id: string; label?: string };
export type SetupRun = {
  revision: number;
  steps: SetupStep[];
  lastRun?: "ok" | "warning" | "failed";
  lastRunError?: string;
  cliRuntimeReady?: boolean;
  running?: boolean;
  cliRuntimeManaged?: boolean;
  cliRuntimeError?: string;
  cliRuntimeErrorCode?: string;
};

export function shouldQueueStartupAutoRunSetup({
  initial,
  remote,
  settings,
}: {
  initial: boolean;
  remote: boolean;
  settings: Pick<DesktopSettings, "autoRunSetup" | "setupRevision" | "network">;
}) {
  return Boolean(
    initial &&
    !remote &&
    settings.autoRunSetup &&
    settings.setupRevision !== undefined &&
    startupSetupAllowed(settings.network)
  );
}

export function shouldAutoRunSetup(
  autoRun: boolean | undefined,
  setup: SetupRun | undefined,
  network: Network | undefined
) {
  return Boolean(
    autoRun && setup?.steps.length && !setup.lastRun && !setup.cliRuntimeReady && startupSetupAllowed(network)
  );
}

export function claimOneShotAutoRunSetup(
  autoRun: boolean | undefined,
  setup: SetupRun | undefined,
  network: Network | undefined,
  consume?: () => void
) {
  if (!autoRun) return false;
  const shouldStart = shouldAutoRunSetup(autoRun, setup, network);
  consume?.();
  return shouldStart;
}
export type SetupEvent =
  | { type: "output"; text: string }
  | { type: "step-start"; step: SetupStep }
  | { type: "step-complete"; result: SetupStep & { status: "ok" | "warning" | "failed" } }
  | {
      type: "complete";
      result: { status?: SetupRun["lastRun"]; exitCode?: number | null; error?: string; persistenceError?: string };
    }
  | { type: "error"; error: string };

export const logLimit = 64 * 1024;
export function appendLog(log: string, text: string) {
  return (log + text).slice(-logLimit);
}

export function streamSetup(
  path: "setup/stream" | "next/setup/tool/stream",
  body: object,
  signal: AbortSignal,
  revision: string | undefined,
  receive: (event: SetupEvent) => void
) {
  return holdLocalWork(() => readSetupStream(path, body, signal, revision, receive));
}

async function readSetupStream(
  path: "setup/stream" | "next/setup/tool/stream",
  body: object,
  signal: AbortSignal,
  revision: string | undefined,
  receive: (event: SetupEvent) => void
) {
  const response = await desktopRequest(`/api/${path}`, {
    timeoutMs: null,
    method: "POST",
    headers: {
      "content-type": "application/json",
      ...(revision !== undefined ? { "x-wgse-workspace-revision": revision } : {}),
    },
    body: JSON.stringify(body),
    signal,
  });
  if (!response.body) throw new Error(setupLabel("noProgress", "No installation progress was received."));
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  let outcome: Extract<SetupEvent, { type: "complete" }>["result"] | undefined;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      const lines = (buffer + (value ?? "")).split("\n");
      buffer = done ? "" : (lines.pop() ?? "");
      if (buffer.length > 2 * 1024 * 1024)
        throw new Error(setupLabel("progressTooLarge", "Installation progress was too large."));
      for (const line of lines) {
        if (!line.trim()) continue;
        const event = JSON.parse(line) as SetupEvent;
        if (event.type === "error") throw new Error(event.error);
        if (event.type === "complete") outcome = event.result;
        receive(event);
      }
      if (done) break;
    }
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
  if (!outcome)
    throw new Error(
      setupLabel("progressClosed", "The progress connection closed. Check installed tools before trying again.")
    );
  return outcome;
}

export function setupNeedsAttention(setup: SetupRun | undefined): boolean {
  return (
    setup?.cliRuntimeReady === false ||
    !!setup?.cliRuntimeError ||
    setup?.lastRun === "warning" ||
    setup?.lastRun === "failed"
  );
}
