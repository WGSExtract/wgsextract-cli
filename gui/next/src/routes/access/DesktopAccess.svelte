<script lang="ts">
  import { ScanLine, Smartphone } from "@lucide/svelte";
  import Avatar from "../../components/Avatar.svelte";
  import OnlineOnlyDialog from "../../components/OnlineOnlyDialog.svelte";
  import { desktopLocation } from "../../desktop-location.ts";
  import { message } from "../../locale.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { text } from "../../strings.ts";
  import { accessText, type DesktopAccessPage } from "./text.ts";
  import {
    approveOnlineOnlyTrack,
    libraryViewerEntry,
    viewerFormat,
    type OpenViewer,
    type ViewerEntry,
  } from "./viewer.ts";
  import ManualViewer from "./ManualViewer.svelte";
  import RemoteViewer from "./RemoteViewer.svelte";

  let {
    page,
    people,
    unassigned,
    open,
  }: {
    page: DesktopAccessPage;
    people: Person[];
    unassigned: GenomeFile[];
    open?: OpenViewer;
  } = $props();
  const { viewer, phone } = accessText;
  const { remote } = desktopLocation();
  let remoteOpening = $state(false);
  const launchDisabled = $derived(remoteOpening && !remote());
  const tracks = $derived(
    [
      ...people.flatMap((person) => person.files.map((file) => ({ file, person }))),
      ...unassigned.map((file) => ({ file, person: undefined })),
    ].filter(({ file }) => file.status !== "being_made" && viewerFormat(file.name))
  );
  let onlineDialog = $state<HTMLDialogElement>();
  let pendingTrack = $state<{ entry: ViewerEntry; opener: HTMLElement }>();

  function chooseTrack(file: GenomeFile, person: string | undefined, button: HTMLElement) {
    const entry = libraryViewerEntry(file, person);
    if (file.status === "online_only") {
      pendingTrack = { entry, opener: button };
      onlineDialog?.showModal();
      return;
    }
    open?.(entry, button);
  }
</script>

<div class="access-page">
  {#if page === "viewer"}
    <header class="heading">
      <div>
        <h1>{viewer.title}</h1>
        <p>{viewer.intro}</p>
      </div>
    </header>
    <p>{open ? viewer.data : remote() ? message("next.access.viewer.onDesktop") : viewer.demo}</p>
    {#if open}
      <ManualViewer {open} disabled={launchDisabled} />
      {#if !remote()}
        <RemoteViewer {open} bind:connecting={remoteOpening} />
      {/if}
      <section aria-labelledby="viewer-tracks">
        <h2 id="viewer-tracks">{viewer.tracks}</h2>
        {#if tracks.length}
          <ul class="sheet track-list">
            {#each tracks as { file, person } (file.id)}
              <li>
                <button
                  type="button"
                  class="track-choice"
                  disabled={launchDisabled}
                  aria-label={viewer.viewFile(file.name)}
                  onclick={(event) => chooseTrack(file, person?.name, event.currentTarget)}
                >
                  <ScanLine size={16} aria-hidden="true" />
                  <span class="filename">{file.name}</span>
                  {#if person || file.status === "online_only"}
                    <small class="track-owner">
                      {#if person}<Avatar {person} size={64} class="track-avatar" />{/if}
                      <span>
                        {[person?.name, file.status === "online_only" ? text.onlineOnly : ""]
                          .filter(Boolean)
                          .join(" · ")}
                      </span>
                    </small>
                  {/if}
                </button>
              </li>
            {/each}
          </ul>
          <OnlineOnlyDialog
            bind:dialog={onlineDialog}
            name={pendingTrack?.entry.name ?? ""}
            confirm={() => {
              const target = pendingTrack;
              pendingTrack = undefined;
              if (target) open?.(approveOnlineOnlyTrack(target.entry), target.opener);
            }}
          />
        {:else}<p>{viewer.noTracks}</p>{/if}
      </section>
    {/if}
    <section class="access-notes" aria-labelledby="viewer-read">
      <h2 id="viewer-read">{viewer.readTitle}</h2>
      <p>{viewer.read}</p>
      <p>{viewer.controls}</p>
    </section>
  {:else}
    <header class="heading">
      <div>
        <h1 class="heading-title"><Smartphone size={18} aria-hidden="true" />{phone.title}</h1>
        <p>{phone.intro}</p>
      </div>
    </header>
    <aside class="notice">
      <Smartphone size={18} aria-hidden="true" />
      <div><strong>{phone.signInTitle}</strong><span>{phone.signInBody}</span></div>
    </aside>
    <p class="access-action">
      <a class="ui-button" href="/next/settings">{phone.openSettings}</a>
    </p>
  {/if}
</div>

<style>
  .access-page {
    max-width: 860px;
  }
  .access-page p {
    max-width: none;
  }
  .access-action {
    margin-block: 16px 0;
  }
  .heading {
    flex-wrap: wrap;
  }
  .heading-title {
    display: inline-flex;
    align-items: center;
    gap: 10px;
  }
  .heading-title :global(svg) {
    flex: none;
  }
  .access-notes {
    margin-block: var(--section-gap);
  }
  h2 {
    margin: 0 0 8px;
    font-size: 19px;
    line-height: 1.3;
  }
  p,
  ul {
    line-height: 1.6;
  }
  .access-notes :is(p, ul) {
    margin: 0;
    max-width: none;
    color: var(--c-text-2);
  }
  .access-notes p + p {
    margin-top: 8px;
  }
  ul {
    padding-inline-start: 20px;
  }
  li + li {
    margin-top: 8px;
  }
  .track-list {
    list-style: none;
    padding: 0;
    margin: 0;
  }
  .track-list li + li {
    margin: 0;
    border-top: 1px solid var(--c-border);
  }
  .track-choice {
    display: flex;
    align-items: baseline;
    gap: 6px 10px;
    flex-wrap: wrap;
    width: 100%;
    padding: 9px 12px;
    color: inherit;
    background: none;
    border: 0;
    text-align: start;
    cursor: pointer;
  }
  .track-choice :global(svg) {
    align-self: center;
    flex: none;
  }
  .track-choice:hover:not(:disabled) {
    background: var(--c-surface-2);
  }
  .track-choice:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }
  .track-choice:focus-visible {
    outline-offset: -2px;
  }
  .track-choice small {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    margin-inline-start: auto;
    color: var(--c-text-2);
  }
  .track-owner :global(.track-avatar) {
    width: 20px;
    height: 20px;
    font-size: 10px;
    font-weight: 650;
  }
</style>
