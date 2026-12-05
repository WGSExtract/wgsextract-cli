<script lang="ts">
  import { isLocale, languages, message } from "../locale.ts";
  import { changeLanguage, language } from "./language.svelte.ts";
</script>

<label class="utility-field">
  <span>{message("language.setting.label")}</span>
  <select
    value={language.choice ?? ""}
    disabled={!language.ready || language.saving}
    onchange={(event) => {
      const selected = event.currentTarget.value;
      event.currentTarget.value = language.choice ?? "";
      if (selected === "" || isLocale(selected)) void changeLanguage(selected || null);
    }}
  >
    <option value="">{message("language.setting.systemDefault")}</option>
    {#each Object.entries(languages) as [code, name] (code)}
      <option lang={code} value={code}>{name}</option>
    {/each}
  </select>
</label>
{#if language.failed}<p role="alert">{message("next.settings.languageSaveError")}</p>{/if}
