<script lang="ts">
  import ThemeControl from "../components/ThemeControl.svelte";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import { text } from "../strings.ts";
  import type { DesktopSettings, Theme } from "./api.ts";
  import Desktop from "./Desktop.svelte";
  import LanguageControl from "./LanguageControl.svelte";
  import LinkNamesControl from "./LinkNamesControl.svelte";
  import Setup from "./Setup.svelte";
  import { settingsText as t } from "./strings.ts";

  let {
    route,
    demo = false,
    state,
    failed,
    retry,
    patch,
    theme,
    saveTheme,
    linkNames,
    saveLinkNames,
    showAbout,
    recovered,
    canAdd = false,
    hasAlignment = false,
  }: {
    route: string;
    demo?: boolean;
    state?: DesktopSettings;
    failed: boolean;
    retry: () => void;
    patch: (patch: Partial<DesktopSettings>) => void;
    theme: Theme;
    saveTheme: (theme: Theme) => void;
    linkNames: boolean;
    saveLinkNames: (next: boolean) => void;
    showAbout: () => void;
    recovered: (core: boolean) => void;
    canAdd?: boolean;
    hasAlignment?: boolean;
  } = $props();
</script>

{#if demo}
  <h1>{route === "setup" ? t.setup : text.settings}</h1>
  <p>{t.demo}</p>
  {#if route === "settings"}
    <section class="utility-section">
      <h2>{t.display}</h2>
      <div class="sheet utility-pad">
        <ThemeControl {theme} change={saveTheme} />
        <LanguageControl />
        <LinkNamesControl enabled={linkNames} change={saveLinkNames} />
      </div>
    </section>
  {/if}
  <a class="ui-button" href="/next/tools/programs">{t.reviewTools}</a>
{:else if state}
  {#if route === "setup"}
    <Setup settings={state} changed={patch} {canAdd} {hasAlignment} {recovered} />
  {:else}
    {#key JSON.stringify([state.path, state.target])}
      <Desktop
        settings={state}
        changed={patch}
        {theme}
        changeTheme={saveTheme}
        {linkNames}
        changeLinkNames={saveLinkNames}
        {showAbout}
        focusNetwork={route === "settings/network"}
      />
    {/key}
  {/if}
{:else if failed}
  <FailureNotice fallback={t.loadError} announce="alert">
    {#snippet actions()}<button class="ui-button" type="button" onclick={retry}>{text.retry}</button>{/snippet}
  </FailureNotice>
{:else}
  <p role="status">{t.loading}</p>
{/if}
