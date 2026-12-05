<script lang="ts">
  import { bytes as formatBytes } from "../jobs/format.ts";
  import AllowedRoots from "./AllowedRoots.svelte";
  import { desktop, type DesktopSettings } from "./api.ts";
  import FolderChoice from "./FolderChoice.svelte";
  import { folderSettings, type FolderSetting, type FolderStorage } from "./folders.ts";
  import { formatSetting, parityText, storageWarning } from "./parity-text.ts";
  import { settingsText as t } from "./strings.ts";
  import WorkspaceMove from "./WorkspaceMove.svelte";

  let {
    settings,
    changed,
    disabled,
    onPending,
  }: {
    settings: DesktopSettings;
    changed: (patch: Partial<DesktopSettings>) => void;
    disabled: boolean;
    onPending: (pending: boolean) => void;
  } = $props();
  const labels = $derived(parityText(settings.parityLabels));
  let owner = $state<"workspace" | FolderSetting>();
  let opening = $state(false);
  let openError = $state(false);
  let usage = $state<FolderStorage["bytes"]>();
  let placement = $state<FolderStorage["placement"]>();
  let placementError = $state(false);
  let usageStatus = $state<"loading" | "failed">();

  $effect(() => {
    const revision = settings.workspaceRevision;
    // Refresh only when a configured folder or the workspace changes.
    const paths = folderSettings.map((key) => settings.values[key]).join("\0");
    void paths;
    const controller = new AbortController();
    usage = undefined;
    placement = undefined;
    placementError = false;
    void desktop<FolderStorage>("next/settings/storage", {}, controller.signal, revision)
      .then((result) => {
        if (!controller.signal.aborted) placement = result.placement;
      })
      .catch(() => {
        if (!controller.signal.aborted) placementError = true;
      });
    return () => controller.abort();
  });

  async function checkUsage() {
    usageStatus = "loading";
    try {
      ({ bytes: usage } = await desktop<FolderStorage>(
        "next/settings/storage",
        { usage: true },
        undefined,
        settings.workspaceRevision
      ));
      usageStatus = undefined;
    } catch {
      usageStatus = "failed";
    }
  }

  function usageLabel(key: FolderSetting | "workspace") {
    const bytes = usage?.[key];
    return bytes == null ? undefined : formatSetting(labels.used, "size", formatBytes(bytes));
  }

  function lock(key: NonNullable<typeof owner>, pending: boolean) {
    owner = pending ? key : undefined;
    onPending(pending);
  }

  async function openBundle() {
    opening = true;
    openError = false;
    try {
      await desktop("open-bundle-workspace", {}, undefined, settings.workspaceRevision);
    } catch {
      openError = true;
    } finally {
      opening = false;
    }
  }
</script>

<section class="utility-section" aria-labelledby="folders-title">
  <h2 id="folders-title">{t.folders}</h2>
  <div class="utility-sheet utility-pad">
    <div class="storage-fields">
      <div class="utility-field">
        <span>{t.workspace}<small>{t.workspaceHelp}</small></span>
        <WorkspaceMove
          workspace={settings.workspace}
          workspaceLabel={settings.workspaceLabel}
          defaultLabel={settings.workspaceDefault}
          returnLabel={labels.useDefault}
          freeBytes={settings.workspaceFreeBytes}
          revision={settings.workspaceRevision}
          usage={usageLabel("workspace")}
          warning={storageWarning(labels, placement?.workspace)}
          {labels}
          disabled={disabled || usageStatus === "loading" || (owner !== undefined && owner !== "workspace")}
          onPending={(pending: boolean) => lock("workspace", pending)}
        />
      </div>
      <div class="utility-field">
        <span>{t.bundle}<small>{t.bundleHelp}</small></span>
        <div class="workspace-action">
          <button type="button" class="utility-button" disabled={opening} onclick={openBundle}>{t.openBundle}</button>
          {#if openError}<p role="alert">{t.openBundleError}</p>{/if}
        </div>
      </div>
      {#each folderSettings as setting (setting)}
        {#if Object.hasOwn(settings.values, setting)}
          <FolderChoice
            {setting}
            {settings}
            {labels}
            {changed}
            usage={usageLabel(setting)}
            warning={storageWarning(labels, placement?.[setting])}
            disabled={disabled || usageStatus === "loading" || (owner !== undefined && owner !== setting)}
            pending={(pending: boolean) => lock(setting, pending)}
          />
        {/if}
      {/each}
      <div class="utility-actions storage-usage">
        <button
          type="button"
          class="utility-button"
          disabled={!!owner || usageStatus === "loading"}
          onclick={checkUsage}
        >
          {usage ? labels.refreshUsage : labels.checkUsage}
        </button>
        {#if usageStatus === "loading"}<small role="status">{labels.checkingUsage}</small>{/if}
        {#if usageStatus === "failed"}<small role="alert">{labels.usageUnavailable}</small>{/if}
        {#if placementError}<small>{labels.placementUnavailable}</small>{/if}
      </div>
    </div>
    {#if settings.allowedRoots}
      <AllowedRoots {settings} {changed} disabled={disabled || !!owner} />
    {/if}
  </div>
</section>
