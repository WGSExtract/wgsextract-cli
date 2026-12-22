<script lang="ts">
  import ThemeControl from "../components/ThemeControl.svelte";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import { text } from "../strings.ts";
  import type { DesktopSettings, Theme } from "./api.ts";
  import Desktop from "./Desktop.svelte";
  import LanguageControl from "./LanguageControl.svelte";
  import LinkNamesControl from "./LinkNamesControl.svelte";
  import type { RemoteSignOutControl } from "./remote-access-api.ts";
  import { remoteAccessText as rt, signInText } from "./remote-access-strings.ts";
  import Setup from "./Setup.svelte";
  import { settingsText as t } from "./strings.ts";
  import type { UpdateResult } from "./updates.ts";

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
    update,
    checkUpdate,
    recovered,
    autoRunSetup = false,
    consumeAutoRunSetup,
    canAdd = false,
    remoteSignOut,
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
    update?: UpdateResult;
    checkUpdate?: () => void;
    recovered: (core: boolean) => void;
    autoRunSetup?: boolean;
    consumeAutoRunSetup?: () => void;
    canAdd?: boolean;
    remoteSignOut?: RemoteSignOutControl;
  } = $props();
</script>

{#if demo}
  <div class="heading">
    <div>
      <h1>{route === "setup" ? t.setup : text.settings}</h1>
      <p>{t.demo}</p>
    </div>
  </div>
  {#if route === "settings"}
    <section class="utility-section">
      <h2>{t.display}</h2>
      <div class="settings-rows">
        <ThemeControl {theme} change={saveTheme} />
        <LanguageControl />
        <LinkNamesControl enabled={linkNames} change={saveLinkNames} />
      </div>
    </section>
  {/if}
  <a class="ui-button" href="/next/programs">{t.reviewTools}</a>
{:else if state?.remoteSession}
  <div class="utility-page">
    <div class="heading">
      <div>
        <h1>{rt.activeSessionTitle}</h1>
        <p>{rt.activeSessionBody}</p>
      </div>
    </div>
    <section class="utility-section">
      <h2>{t.display}</h2>
      <div class="settings-rows"><ThemeControl {theme} change={saveTheme} /></div>
    </section>
    {#if remoteSignOut}
      <div class="utility-actions">
        <button
          class="utility-button"
          type="button"
          disabled={remoteSignOut.busy}
          onclick={() => remoteSignOut.signOut(false)}
        >
          {remoteSignOut.error ? text.retry : rt.signOut}
        </button>
      </div>
      {#if remoteSignOut.error}
        <p role="alert">{signInText.signOutFailed}</p>
      {/if}
    {/if}
  </div>
{:else if failed}
  <FailureNotice fallback={t.loadError} announce="alert">
    {#snippet actions()}<button class="ui-button" type="button" onclick={retry}>{text.retry}</button>{/snippet}
  </FailureNotice>
{:else if state}
  {#if route === "setup"}
    <Setup settings={state} changed={patch} {canAdd} {recovered} {autoRunSetup} {consumeAutoRunSetup} />
  {:else}
    {#key JSON.stringify([state.path, state.target])}
      <Desktop
        settings={state}
        changed={patch}
        {theme}
        changeTheme={saveTheme}
        {linkNames}
        changeLinkNames={saveLinkNames}
        {update}
        {checkUpdate}
        focusNetwork={route === "settings/network"}
      />
    {/key}
  {/if}
{:else}
  <p role="status">{t.loading}</p>
{/if}
