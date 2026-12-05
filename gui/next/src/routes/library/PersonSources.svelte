<script lang="ts">
  import { message } from "../../locale.ts";
  import { Info } from "@lucide/svelte";
  import Status from "../../components/Status.svelte";
  import { formatPercent } from "../../coverage/model.ts";
  import type { Job } from "../../jobs/api.ts";
  import { bytes } from "../../jobs/format.ts";
  import { jobsText } from "../../jobs/text.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import { text } from "../../strings.ts";
  import ViewerButton from "../access/ViewerButton.svelte";
  import { libraryViewerEntry, viewerFormat, type OpenViewer } from "../access/viewer.ts";
  import { learnHref } from "../learn/routes.ts";
  import TermLink from "../learn/TermLink.svelte";
  import FileActions from "./FileActions.svelte";
  import CompressedCopy from "./CompressedCopy.svelte";
  import {
    buildReference,
    copyIds,
    coverageDepth,
    fileDepth,
    fileIssue,
    fileKind,
    genomeGroups,
    guidedFileHref,
    referenceHref,
    referenceIssue,
    sourceFolder,
  } from "./model.ts";

  let {
    person,
    files,
    review,
    unlist,
    openViewer,
    preferred,
    work,
    showCoverage,
  }: {
    person: Person;
    files: GenomeFile[];
    review: (files: GenomeFile[]) => void;
    unlist?: (file: GenomeFile) => void;
    openViewer?: OpenViewer;
    preferred?: GenomeFile;
    work?: Job;
    showCoverage: (id: string) => void;
  } = $props();
  const callsOnly = $derived(
    files.some((file) => file.tag === "VCF" || file.tag === "gVCF") &&
      !files.some((file) => file.tag === "BAM" || file.tag === "CRAM")
  );
  const mixed = $derived(
    files.some((file) => file.tag === "RAW") && files.some((file) => file.tag === "BAM" || file.tag === "CRAM")
  );
  const copies = $derived(copyIds(files));
  const alignmentInUse = $derived(
    preferred ?? files.find((file) => (file.tag === "BAM" || file.tag === "CRAM") && !fileIssue(file))
  );
</script>

<ul class="sheet sheet-rows source-files">
  {#each genomeGroups(files.filter((file) => !copies.has(file.id))) as group (group.files[0].id)}
    {@const file = group.files[0]}
    {@const copy = file.compressed_copy_id ? files.find(({ id }) => id === file.compressed_copy_id) : undefined}
    {@const issue = fileIssue(file)}
    {@const alignment = file.tag === "BAM" || file.tag === "CRAM"}
    {@const pending = file.status === "being_made"}
    {@const current = pending && file.job === work?.id ? work : undefined}
    {@const building = current?.status === "running" && !current.cancel_requested}
    {@const unverified = alignment && file.readiness?.coordinate_sorted === undefined}
    {@const folder = sourceFolder(file)}
    <li class="sheet-pad">
      <div class="source-heading">
        <div class="source-identity">
          <div class="source-title">
            <span class="tag">
              {#if file.tag === "CRAM"}<TermLink term="cram" />{:else}{file.tag === "RAW" ? "KIT" : file.tag}{/if}
            </span>
            <span class="filename">{group.name}</span>
          </div>
          {#if preferred?.id === file.id}<span class="source-role">{message("next.intake.preferredSource")}</span>{/if}
          {#if folder}<small class="source-folder">{folder}</small>{/if}
        </div>
        {#if copy}<CompressedCopy {copy} open={openViewer} person={person.name} />
          {#if fileIssue(copy)}<Status tone="needs_fix">{fileIssue(copy)}</Status>{/if}
        {:else}<Status
            tone={building
              ? "being_made"
              : issue
                ? "needs_fix"
                : file.tag === "FASTQ" || unverified || pending
                  ? "neutral"
                  : "ready"}
          >
            {building
              ? text.beingMade
              : (issue ??
                (current?.status === "queued"
                  ? text.queued
                  : current?.status === "running"
                    ? jobsText.stopping
                    : pending || unverified
                      ? text.checkBeforeUse
                      : file.tag === "FASTQ"
                        ? text.rawReads
                        : text.ready))}
          </Status>{/if}
        {#if unlist || (openViewer && !pending && viewerFormat(file.name))}
          <div class="source-actions">
            {#if openViewer && !pending && viewerFormat(file.name)}
              <ViewerButton entry={libraryViewerEntry(file, person.name)} open={openViewer} />
            {/if}
            {#if unlist}
              <FileActions files={copy ? [...group.files, copy] : group.files} label={group.name} {review} {unlist} />
            {/if}
          </div>
        {/if}
      </div>
      {#if alignment}
        <div class="source-metadata">
          <span>{[buildReference(file), bytes(file.size_gb * 1e9)].filter(Boolean).join(" · ")}</span>
          {#if !pending}
            {@const depth = coverageDepth(file)}
            {@const mapped = file.coverage?.mapped_pct}
            <button
              type="button"
              class="source-coverage"
              aria-controls="person-coverage"
              onclick={() => showCoverage(file.id)}
            >
              {[
                depth && message("next.coverage.sourceMean", { depth }),
                mapped !== undefined && message("next.coverage.sourceMapped", { percent: formatPercent(mapped) }),
              ]
                .filter(Boolean)
                .join(" · ") || message("next.coverage.sourceUnmeasured")}
            </button>
          {/if}
        </div>
      {:else}
        <dl class="file-facts">
          <div>
            <dt>{text.kind}</dt>
            <dd>{file.kit ?? fileKind(file.tag)}</dd>
          </div>
          {#if fileDepth(file) !== undefined}
            <div>
              <dt>{text.depth}</dt>
              <dd>{fileDepth(file)}</dd>
            </div>
          {/if}
          {#if file.tag === "VCF" || file.tag === "gVCF"}
            <div>
              <dt>{text.caller}</dt>
              <dd>{file.caller ?? text.referenceUnknown}</dd>
            </div>
          {/if}
          {#if buildReference(file)}
            <div>
              <dt>{text.build} · <TermLink term="reference">{text.referenceTerm}</TermLink></dt>
              <dd>{buildReference(file) || text.referenceUnknown}</dd>
            </div>
          {/if}
          <div>
            <dt>{text.size}</dt>
            <dd>{bytes(group.files.reduce((sum, member) => sum + member.size_gb, 0) * 1e9)}</dd>
          </div>
        </dl>
      {/if}
      {#if preferred?.id === file.id}<p>
          {message("next.ui.routes.personSources.this-verified-realignment-is-the-suggested")}
        </p>{/if}
      {#if file.tag === "RAW"}
        <p>
          {message("next.ui.routes.personSources.a-dna-test-kit-samples-selected")}
        </p>
        {#if !issue}<a href={guidedFileHref("ancestry", person.id, file.id)}>
            {message("next.ui.routes.personSources.estimate-proportions-from-this-kit")}
          </a>{/if}
      {:else if file.tag === "FASTQ"}
        <p>
          {#if group.files.length > 1}{message("next.intake.namedPair")}{/if}
          {alignmentInUse
            ? message("next.ui.routes.personSources.raw-reads-with-alignment", { file: alignmentInUse.name })
            : message("next.ui.routes.personSources.raw-reads-without-alignment")}
        </p>
      {/if}
      {#if referenceIssue(file) && file.ref}
        <p><a href={referenceHref(file.ref)}>{text.referenceNeeded(file.ref)}</a></p>
      {/if}
      {#if mixed && alignment}
        <p>
          {message("next.ui.routes.personSources.sequencing-reads-cover-sites-a-dna")}
          {#if issue}{message("next.ui.routes.personSources.once-this-file-is-fixed-you")}
          {:else if !pending}<a href={guidedFileHref("ancestry", person.id, file.id)}>
              {message("next.ui.routes.personSources.use-this-sequencing-file-for-ancestry")}
            </a>{/if}
        </p>
      {/if}
    </li>
  {/each}
</ul>
{#if mixed}
  <details class="source-lesson">
    <summary>{message("next.ui.routes.personSources.a-kit-and-a-genome-what")}</summary>
    <p>
      {message("next.ui.routes.personSources.a-kit-checks-a-fixed-set")}
      <a href={learnHref("sequencing", "sample")}>
        {message("next.ui.routes.personSources.microarrays-versus-sequencing")}
      </a>
    </p>
  </details>
{/if}
{#if callsOnly}
  <aside class="notice calls-note">
    <Info size={19} aria-hidden="true" />
    <div>
      <strong>{message("next.ui.routes.personSources.a-vcf-holds-variants-not-reads")}</strong>
      <p>
        {message("next.ui.routes.personSources.a-missing-site-isn-t-the")}
      </p>
      <details class="source-lesson">
        <summary>{message("next.ui.routes.personSources.what-s-a-vcf-and-when")}</summary>
        <p><a href={learnHref("variants", "missing")}>{text.variantSourceHelp}</a></p>
      </details>
    </div>
  </aside>
{/if}

<style>
  .source-files {
    list-style: none;
    margin: 0;
    padding: 0;
  }
  .source-heading,
  .source-title,
  .source-actions {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: var(--sp-1) var(--sp-2);
  }
  .source-heading {
    overflow-wrap: anywhere;
  }
  .source-identity {
    flex: 1 1 17rem;
    min-inline-size: 0;
  }
  .source-title {
    flex-wrap: nowrap;
  }
  .source-folder,
  .source-role {
    display: block;
    color: var(--c-text-2);
    margin-block-start: var(--sp-1);
  }
  .source-role {
    color: var(--c-primary);
    font-size: var(--fs-xs);
    font-weight: 650;
  }
  .source-heading > :global(.status) {
    font-size: var(--fs-sm);
  }
  .source-metadata {
    display: flex;
    flex-wrap: wrap;
    gap: 4px 12px;
    margin-block-start: 8px;
    color: var(--c-text-2);
    font-size: 13px;
  }
  .source-coverage {
    padding: 0;
    border: 0;
    background: none;
    color: var(--c-primary);
    font: inherit;
    text-align: start;
    text-decoration: underline;
    cursor: pointer;
  }
  .source-coverage:hover {
    color: var(--c-primary-hover);
  }
  p,
  a {
    font-size: 13px;
  }
  li p {
    margin-block: 9px 5px;
  }
  a {
    color: var(--c-primary);
  }
  .calls-note {
    align-items: flex-start;
    background: var(--c-surface);
    border-color: var(--c-border);
    color: var(--c-text);
    margin-top: 10px;
  }
  .calls-note :global(svg) {
    flex: none;
    color: var(--v2-y);
  }
  .calls-note p {
    margin: 1px 0 0;
  }
  .calls-note .source-lesson {
    border: 0;
    padding: 0;
    margin-block-start: var(--sp-2);
  }
  .source-lesson {
    border-top: 1px solid var(--c-border);
    margin-block: 10px 0;
    padding-block-start: 7px;
    color: var(--c-text-2);
    font-size: 13px;
  }
  summary {
    cursor: pointer;
  }
</style>
