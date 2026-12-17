<script lang="ts">
  import { useTypesPolicy, type PolicyUseType } from "../../../app/shared/policy.ts";
  import { message } from "../locale.ts";
  import { parseSettingsUseType } from "../use-type.ts";
  import { desktop, DesktopResponseError, type DesktopSettings } from "./api.ts";
  import { settingsText as t } from "./strings.ts";

  let {
    settings,
    changed,
    firstRun = false,
  }: {
    settings: DesktopSettings;
    changed: (patch: Partial<DesktopSettings>) => void;
    firstRun?: boolean;
  } = $props();

  const groupName = $props.id();
  const options = useTypesPolicy().ordered_use_types;
  const current = $derived(parseSettingsUseType(settings.values.use_type));
  let pending = $state<PolicyUseType>();
  const displayed = $derived(pending ?? current);
  const invalidStored = $derived(current === undefined && !pending);
  let busy = $state(false);
  let saved = $state(false);
  let error = $state<string>();

  async function selectUseType(next: PolicyUseType) {
    if (busy || next === current) return;
    busy = true;
    pending = next;
    saved = false;
    error = undefined;
    try {
      const { values: persisted } = await desktop<Pick<DesktopSettings, "values">>(
        "next/settings/save",
        { path: settings.path, target: settings.target, values: { use_type: next } },
        undefined,
        settings.workspaceRevision
      );
      changed({ values: { ...settings.values, use_type: persisted.use_type ?? next } });
      saved = true;
    } catch (err) {
      error = err instanceof DesktopResponseError ? `${t.useTypeError} (${err.message})` : t.useTypeError;
    } finally {
      pending = undefined;
      busy = false;
    }
  }
</script>

<section class="utility-section" aria-labelledby="use-type-title">
  <h2 id="use-type-title" tabindex="-1">{t.useType}</h2>
  <div class="settings-rows">
    <div class="use-type-block">
      <p class="use-type-intro">{firstRun ? t.useTypeHelp : t.useTypeSettingsHelp}</p>
      <fieldset class="use-type-choices" disabled={busy || !settings.path} aria-labelledby="use-type-title">
        {#each options as option (option)}
          <label class="use-type-option" class:selected={option === displayed}>
            <input
              type="radio"
              name={groupName}
              value={option}
              checked={option === displayed}
              onchange={() => void selectUseType(option)}
            />
            <span>
              <strong>{t.useTypeOptions[option].label}</strong>
              <small>{t.useTypeOptions[option].help}</small>
            </span>
          </label>
        {/each}
      </fieldset>
      {#if invalidStored && !error}<p class="use-type-feedback" role="alert">
          {message("next.policy.useTypeLoadFailed")}
        </p>{/if}
      {#if saved}<p class="use-type-feedback" role="status">{t.useTypeSaved}</p>{/if}
      {#if error}<p class="use-type-feedback" role="alert">{error}</p>{/if}
    </div>
  </div>
</section>

<style>
  .use-type-block {
    display: grid;
    gap: var(--sp-2);
  }
  .use-type-intro {
    margin: 0;
    font-size: var(--fs-sm);
    color: var(--c-text-2);
  }
  .use-type-choices {
    display: grid;
    gap: 0;
    margin: 0;
    padding: 0;
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    overflow: clip;
  }
  .use-type-option {
    display: flex;
    align-items: start;
    gap: 10px;
    padding: 10px 12px;
    cursor: pointer;
    background: var(--c-surface);
  }
  .use-type-option + .use-type-option {
    border-top: 1px solid var(--c-border);
  }
  .use-type-option.selected {
    background: var(--c-info-soft);
  }
  .use-type-option:focus-within {
    outline: 2px solid var(--c-primary);
    outline-offset: -2px;
  }
  .use-type-option input[type="radio"] {
    flex: none;
    inline-size: 16px;
    block-size: 16px;
    margin: 2px 0 0;
    accent-color: var(--c-primary);
  }
  .use-type-option strong {
    display: block;
    font-weight: 600;
  }
  .use-type-option small {
    display: block;
    color: var(--c-text-2);
    font-size: var(--fs-xs);
  }
  .use-type-feedback {
    margin: 0;
    font-size: var(--fs-sm);
  }
</style>
