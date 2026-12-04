<script lang="ts">
  import { Wrench } from "@lucide/svelte";
  import GenomeTable from "../../GenomeTable.svelte";
  import type { Job } from "../../jobs/api.ts";
  import { bytes } from "../../jobs/format.ts";
  import { diskSize, type Disk, type GenomeFile, type JobUpdate, type Person } from "../../library.ts";
  import { referenceText } from "../../references/strings.ts";
  import { text } from "../../strings.ts";
  import { fileIssue, needsReferenceDownload } from "./model.ts";

  let { people, unassigned, unlisted, files, jobs, progress, disks, disksStale, review, unlist, restore }: {
    people: Person[]; unassigned: GenomeFile[]; unlisted: GenomeFile[]; files: GenomeFile[];
    jobs: ReadonlyMap<string, Job>; progress: Record<string, JobUpdate>; disks: Disk[]; disksStale: boolean;
    review: (files: GenomeFile[]) => void; unlist?: (file: GenomeFile) => void; restore?: (file: GenomeFile) => void;
  } = $props();
  const needsFix = $derived(files.filter(fileIssue));
  const singleFix = $derived(needsFix.length === 1 ? needsFix[0] : undefined);
  const downloadSize = $derived(singleFix && needsReferenceDownload(singleFix) ? singleFix.readiness?.reference_download_bytes : undefined);

  function diskBudget(disk: Disk) {
    if (disk.reserved_gb === null) return disk.known_reserved_gb > 0
      ? text.diskSomeEstimated(diskSize(disk.known_reserved_gb))
      : text.diskBudgetUnknown;
    return disk.reserved_gb > 0 ? text.diskBudget(diskSize(disk.reserved_gb)) : "";
  }
</script>

{#if !people.length && !files.length}
  <p>{text.noLibrary} <a href="#references/examples">{referenceText.examplesLink}</a></p>
{:else}
  {#if needsFix.length}
    <aside class="notice library-notice">
      <Wrench size={19} aria-hidden="true" />
      <div>
        <strong>{text.reviewCount(needsFix.length)}</strong>
        <span>{singleFix ? `${singleFix.name} · ${fileIssue(singleFix)}` : text.reviewFixHelp}</span>
      </div>
      <button type="button" class="quiet next-action" onclick={() => review(needsFix)}>
        {downloadSize ? `${text.reviewFix} · ${bytes(downloadSize)}` : text.reviewFix}
      </button>
    </aside>
  {/if}
  <GenomeTable {people} {unassigned} inventory={files} {jobs} {progress} {review} {unlist} />
{/if}
<nav class="library-task-links" aria-label={text.quickTasks}>
  <a href="#dna-test">{text.dnaTest}</a><a href="#convert">{text.convert}</a><a href="#ancestry">{text.ancestry}</a>
</nav>
{#if restore && unlisted.length}
  <details class="unlisted-files">
    <summary>{text.unlistedFiles} ({unlisted.length})</summary>
    <ul>
      {#each unlisted as file (file.id)}
        <li>
          <div>
            <span class="tag">{file.tag}</span> <span class="filename">{file.name}</span>
            {#if file.location}<div class="library-path">{file.location}</div>{/if}
          </div>
          <button type="button" class="quiet" aria-label={text.restoreNamed(file.name, file.location)}
            onclick={() => restore?.(file)}>{text.restoreFile}</button>
        </li>
      {/each}
    </ul>
  </details>
{/if}
{#if disks.length}
  <ul class="disk-note" aria-label={text.diskSpace}>
    {#each disks as disk (disk.id)}
      {@const budget = diskBudget(disk)}
      <li>{text.freeOn(diskSize(disk.free_gb), disk.name)}{budget ? ` · ${budget}` : ""}</li>
    {/each}
  </ul>
  {#if disksStale}<p class="disk-note">{text.diskEstimateStale}</p>{/if}
{/if}
