<script lang="ts">
  import { onMount } from "svelte";
  let control: HTMLDivElement;
  onMount(() => {
    if (location.hash === "#allowed-roots") {
      control.focus();
      control.scrollIntoView({ block: "center" });
    }
  });
  import { resolveWorkspaceDisplayPath } from "../../../app/shared/workspace-paths.ts";
  import { allowedRootsError, updateAllowedRoots, type AllowedRootsChange } from "./allowed-roots.ts";
  import { pickAllowedFolder, type DesktopSettings } from "./api.ts";
  import { settingsText as t } from "./strings.ts";
  let {
    settings,
    changed,
    disabled,
  }: {
    settings: DesktopSettings;
    changed: (patch: Partial<DesktopSettings>) => void;
    disabled: boolean;
  } = $props();
  let pending = $state<Exclude<AllowedRootsChange, { action: "apply" } | { action: "set_access_only" }>>();
  let busy = $state(false);
  let applied = $state(false);
  let stillBusy = $state(false);
  let error = $state("");

  async function toggleAccessOnly(accessOnly: boolean) {
    if (busy || disabled || settings.remote) return;
    busy = true;
    error = "";
    try {
      const { rootsRestartFailed, ...patch } = await updateAllowedRoots(settings, {
        action: "set_access_only",
        accessOnly,
      });
      changed(patch);
      if (rootsRestartFailed) error = t.rootsRestartFailed;
    } catch (cause) {
      error = allowedRootsError(cause);
    } finally {
      busy = false;
    }
  }

  // Preserve the user's saved access-only preference across UI switches; only the checkbox changes it.

  async function pick() {
    busy = true;
    error = "";
    applied = false;
    stillBusy = false;
    try {
      const picked = await pickAllowedFolder(t.addRoot, settings.workspace);
      if (picked) pending = { action: "add", ...picked };
    } catch {
      error = t.pickError;
    } finally {
      busy = false;
    }
  }

  async function save() {
    if (!pending || busy || disabled) return;
    busy = true;
    error = "";
    applied = false;
    stillBusy = false;
    try {
      const { rootsRestartFailed, ...patch } = await updateAllowedRoots(settings, pending);
      changed(patch);
      pending = undefined;
      if (rootsRestartFailed) error = t.rootsRestartFailed;
      else applied = !patch.rootsRestartRequired;
    } catch (cause) {
      error = allowedRootsError(cause);
    } finally {
      busy = false;
    }
  }

  async function applyPending() {
    if (busy || disabled) return;
    busy = true;
    error = "";
    applied = false;
    stillBusy = false;
    try {
      const { rootsRestartFailed, ...patch } = await updateAllowedRoots(settings, { action: "apply" });
      changed(patch);
      if (rootsRestartFailed) {
        error = t.rootsRestartFailed;
      } else {
        applied = !patch.rootsRestartRequired;
        stillBusy = Boolean(patch.rootsRestartRequired);
      }
    } catch (cause) {
      error = allowedRootsError(cause);
    } finally {
      busy = false;
    }
  }
</script>

<div class="utility-field allowed-roots" id="allowed-roots" tabindex="-1" bind:this={control}>
  <span>{t.roots}<small>{t.rootsHelp}</small></span>
  <div>
    <label class="roots-access-only" style="display:flex;align-items:center;gap:0.5rem;margin-bottom:0.5rem;">
      <input
        type="checkbox"
        checked={Boolean(settings.allowedRootsAccessOnly)}
        disabled={busy || disabled || !!settings.remote}
        onchange={(event) => void toggleAccessOnly(event.currentTarget.checked)}
      />
      <span>{t.rootsAccessOnly}</span>
    </label>
    {#if settings.allowedRoots?.length}
      <ul class="roots-list">
        {#each settings.allowedRoots as folder, index (`${index}:${folder}`)}
          {@const label = resolveWorkspaceDisplayPath(settings.allowedRootLabels?.[index] ?? folder, {
            users: settings.workspace,
            bundle: settings.bundleWorkspace,
          })}
          <li class="utility-spread">
            <code>{label}</code>
            {#if !settings.remote}<button
                type="button"
                class="utility-button"
                disabled={busy || disabled || !!pending}
                aria-label={t.removeRootLabel(label)}
                onclick={() => {
                  error = "";
                  applied = false;
                  stillBusy = false;
                  pending = { action: "remove", folder };
                }}
              >
                {t.removeRoot}
              </button>{/if}
          </li>
        {/each}
      </ul>
    {:else}
      <p class="roots-empty">{t.noRoots}</p>
    {/if}
    {#if !settings.remote}<button
        class="utility-button"
        type="button"
        disabled={busy || disabled || !!pending}
        onclick={pick}
      >
        {t.addRoot}
      </button>{/if}
    {#if pending}
      <div class="workspace-confirm" role="group" aria-labelledby="root-confirm-title">
        <strong id="root-confirm-title">{pending.action === "add" ? t.allowRoot : t.removeRootConfirm}</strong>
        <code class="workspace-destination">
          {pending.action === "add" ? pending.confirmedCanonicalPath : pending.folder}
        </code>
        <p>{pending.action === "add" ? t.allowRootHelp : t.removeRootHelp}</p>
        <div class="utility-actions">
          <button type="button" class="primary" disabled={busy || disabled} onclick={save}>
            {pending.action === "add" ? t.allowRootAction : t.removeRoot}
          </button>
          <button
            type="button"
            class="utility-button"
            disabled={busy}
            onclick={() => {
              pending = undefined;
              error = "";
            }}
          >
            {t.cancel}
          </button>
        </div>
      </div>
    {/if}
    {#if settings.rootsRestartRequired}
      {#if !error}<p role="status">{stillBusy ? t.applyRootsBusy : t.restartRoots}</p>{/if}
      {#if !settings.remote}
        <button type="button" class="utility-button" disabled={busy || disabled || !!pending} onclick={applyPending}>
          {t.applyRootsNow}
        </button>
      {/if}
    {:else if applied}
      <p role="status">{t.rootsApplied}</p>
    {/if}
    {#if error}<p role="alert">{error}</p>{/if}
  </div>
</div>
