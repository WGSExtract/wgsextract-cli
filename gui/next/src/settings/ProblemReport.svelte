<script lang="ts">
  import { desktop, type DesktopSettings, type Inventory } from "./api.ts";
  import { settingsText as t } from "./strings.ts";
  let { settings }: { settings: DesktopSettings } = $props();
  let preview = $state("");
  let busy = $state(false);
  let copy = $state<"done" | "failed">();

  async function prepare() {
    busy = true;
    copy = undefined;
    let inventory: Inventory;
    try {
      inventory = await desktop<Inventory>("next/tools", {}, undefined, settings.workspaceRevision);
    } catch {
      inventory = { status: "check_failed" };
    }
    const app = settings.appVersion?.match(/^\d+(?:\.\d+){1,3}$/)?.[0] ?? "unknown";
    preview = [
      "WGS Extract desktop problem report",
      `App: ${app} (Next)`,
      `CLI: ${inventory.status === "ok" ? (inventory.cliVersion ?? "unknown") : "not verified"}`,
      `Tool check: ${inventory.status}`,
      `Network choice: ${settings.network.consent}`,
      `Network mode: ${settings.network.consent === "pending" ? "off (waiting for consent)" : settings.network.mode}`,
      `Update checks permitted: ${settings.network.consent !== "pending" && settings.network.mode !== "off" && settings.network.allowUpdateChecks}`,
      `Saved keep awake: ${settings.values.keep_awake}`,
      `Saved analysis concurrency: ${settings.values.server_max_jobs ?? "not managed here"}`,
      `Output override: ${settings.values.output_directory ? "set" : "not set"}`,
      `Temporary folder override: ${settings.values.temp_directory ? "set" : "not set"}`,
      `Additional allowed folders: ${settings.allowedRoots?.length ?? "not managed here"}`,
      `Allowed folder changes pending restart: ${settings.rootsRestartRequired ?? false}`,
      ...(inventory.status === "ok"
        ? [
            "",
            "Offline tool inventory:",
            ...inventory.tools.map(
              ({ name, status, version, group }) => `  ${name}: ${status}${version ? ` (${version})` : ""} [${group}]`
            ),
          ]
        : []),
    ].join("\n");
    busy = false;
  }

  async function copyPreview() {
    try {
      await navigator.clipboard.writeText(preview);
      copy = "done";
    } catch {
      copy = "failed";
    }
  }
</script>

<div class="utility-field">
  <span>{t.report}<small>{t.reportHelp}</small></span>
  <div class="utility-actions">
    <button class="utility-button" type="button" disabled={busy} onclick={prepare}>
      {preview ? t.refreshReport : t.previewReport}
    </button>
  </div>
</div>
{#if busy}<p role="status">{t.checking}</p>{/if}
{#if preview}
  <div class="report-preview">
    <label for="report-preview">{t.reportPreview}</label>
    <textarea id="report-preview" readonly rows="9" value={preview}></textarea>
    <div class="utility-actions">
      <button class="utility-button" type="button" disabled={busy} onclick={copyPreview}>{t.copyReport}</button>
      <button
        class="utility-button"
        type="button"
        disabled={busy}
        onclick={() => {
          preview = "";
          copy = undefined;
        }}
      >
        {t.closePreview}
      </button>
      {#if copy === "done"}<span role="status">{t.copiedReport}</span>{/if}
      {#if copy === "failed"}<span role="alert">{t.copyFailed}</span>{/if}
    </div>
  </div>
{/if}
