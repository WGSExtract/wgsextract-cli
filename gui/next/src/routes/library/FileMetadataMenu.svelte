<script lang="ts">
  import { setFilesOrigin, setPrimaryFile, type FileOrigin } from "../../library-edit.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import {
    canSetPrimary,
    metaText,
    nextFileOrigin,
    primaryTargets,
    removeOutputsErrorMessage,
    type LibraryManage,
  } from "./metadata-text.ts";

  let {
    person,
    files,
    manage,
    onDone,
    onError,
  }: {
    person: Person;
    files: GenomeFile[];
    manage: LibraryManage;
    onDone: () => void;
    onError?: (message: string) => void;
  } = $props();

  let busy = $state(false);
  const targets = $derived(primaryTargets(files));
  const lead = $derived(targets[0]);
  const mate = $derived(targets[1]);
  const primaryEligible = $derived(canSetPrimary(files));
  const targetOrigin = $derived<FileOrigin>(nextFileOrigin(lead?.origin));

  async function choosePrimary() {
    if (!lead || busy) return;
    busy = true;
    onDone();
    try {
      await setPrimaryFile(person.id, lead.id, manage.version, AbortSignal.timeout(15_000), mate?.id);
      await manage.edited(metaText.primarySaved);
    } catch (reason) {
      const { stale, message } = removeOutputsErrorMessage(reason);
      onError?.(message);
      if (stale) manage.reload();
    } finally {
      busy = false;
    }
  }

  async function toggleOrigin() {
    if (!files.length || busy) return;
    busy = true;
    onDone();
    try {
      await setFilesOrigin(
        files.map((item) => item.id),
        targetOrigin,
        manage.version,
        AbortSignal.timeout(15_000)
      );
      await manage.edited(
        files.length === 1
          ? targetOrigin === "lab"
            ? metaText.originLabSaved
            : metaText.originGeneratedSaved
          : metaText.originSavedMany(targetOrigin, files.length)
      );
    } catch (reason) {
      const { stale, message } = removeOutputsErrorMessage(reason);
      onError?.(message);
      if (stale) manage.reload();
    } finally {
      busy = false;
    }
  }
</script>

{#if primaryEligible}
  <button type="button" disabled={busy} onclick={choosePrimary}>{metaText.setPrimary}</button>
{/if}
{#if lead && lead.status !== "being_made"}
  <button type="button" disabled={busy} onclick={toggleOrigin}>
    {targetOrigin === "lab" ? metaText.markLab : metaText.markGenerated}
  </button>
{/if}
