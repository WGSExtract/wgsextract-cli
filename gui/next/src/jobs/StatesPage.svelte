<script lang="ts">
  import { toolTaskHref } from "../tasks/routes.ts";
  import { message } from "../locale.ts";
  import { BookOpen, Eye, HardDrive, LockKeyhole, Package, ShieldCheck, TriangleAlert, WifiOff } from "@lucide/svelte";
  import StateEmpty from "../components/StateEmpty.svelte";
  import StateLoading from "../components/StateLoading.svelte";
  import StateNotice from "../components/StateNotice.svelte";
  import LibraryEmpty from "../routes/library/LibraryEmpty.svelte";
  import { recoveryLink } from "./details.ts";
  import { jobsText } from "./text.ts";
  import { statesText as text } from "./states.ts";

  let { canAdd }: { canAdd: boolean } = $props();
  const examples = $derived([
    {
      context: message("next.statesPage.example.folderNotAllowed.context"),
      kind: "failed",
      icon: LockKeyhole,
      title: message("next.statesPage.example.folderNotAllowed.title"),
      description: message("next.statesPage.example.folderNotAllowed.description"),
      code: "path_not_allowed",
      action: message("next.statesPage.example.folderNotAllowed.action"),
      href: "/next/settings",
    },
    {
      context: message("next.statesPage.example.diskFull.context"),
      kind: "failed",
      icon: HardDrive,
      title: message("next.statesPage.example.diskFull.title"),
      description: message("next.statesPage.example.diskFull.description"),
      action: message("next.statesPage.example.diskFull.action"),
      href: toolTaskHref("realign"),
    },
    {
      context: message("next.context.openingCram"),
      kind: "interrupted",
      icon: BookOpen,
      title: message("next.context.cramReference"),
      description: message("next.context.cramReferenceHelp"),
      code: "reference_missing",
      action: message("next.settings.reviewReferences"),
      href: recoveryLink("reference_missing")?.href ?? "/next/references/genomes",
    },
    {
      context: message("next.statesPage.example.viewerMissing.context"),
      kind: "failed",
      title: message("next.statesPage.example.viewerMissing.title"),
      description: message("next.statesPage.example.viewerMissing.description"),
      action: message("next.statesPage.example.viewerMissing.action"),
      href: "/next/",
    },
    {
      context: message("next.statesPage.example.programMissing.context"),
      kind: "info",
      icon: Package,
      title: message("next.statesPage.example.programMissing.title"),
      description: message("next.statesPage.example.programMissing.description"),
      action: message("next.statesPage.example.programMissing.action"),
      href: "/next/programs",
    },
    {
      context: message("next.statesPage.example.delayed.context"),
      kind: "delayed",
      title: jobsText.disconnected,
      description: message("next.statesPage.example.delayed.description"),
    },
    {
      context: message("next.statesPage.example.phoneReadOnly.context"),
      kind: "info",
      icon: Eye,
      title: message("next.statesPage.example.phoneReadOnly.title"),
      description: message("next.statesPage.example.phoneReadOnly.description"),
      action: message("next.statesPage.example.phoneReadOnly.action"),
    },
    {
      context: message("next.statesPage.example.phoneDelete.context"),
      kind: "interrupted",
      icon: ShieldCheck,
      title: message("next.statesPage.example.phoneDelete.title"),
      description: message("next.statesPage.example.phoneDelete.description"),
      action: message("next.statesPage.example.phoneDelete.action"),
    },
  ] as const);
</script>

<div class="jobs-page">
  <header class="heading">
    <div>
      <h1>{text.title}</h1>
      <p>{text.intro}</p>
    </div>
  </header>

  <section class="job-section state-example" aria-label={message("next.ui.jobs.statesPage.empty-library-example")}>
    <p>{message("next.ui.jobs.statesPage.library-before-anything-is-added")}</p>
    <LibraryEmpty {canAdd} />
  </section>

  <section class="job-section state-example" aria-label={message("next.ui.jobs.statesPage.loading-example")}>
    <p>{message("next.ui.jobs.statesPage.adding-a-file-while-wgs-extract")}</p>
    <StateLoading example label={message("next.ui.jobs.statesPage.reading-the-header-of-example-bam")} />
  </section>

  <section class="job-section" aria-labelledby="gallery-problems">
    <h2 id="gallery-problems">{message("next.ui.jobs.statesPage.problems")}</h2>
    <div class="problem-examples">
      {#each examples as entry (entry.context)}
        <div class="state-example">
          <p>{entry.context}</p>
          <StateNotice kind={entry.kind} title={entry.title} recovering={entry.kind === "delayed"}>
            {#snippet description()}
              {entry.description}
              {#if "code" in entry}<code>{entry.code}</code>{/if}
            {/snippet}
            {#snippet icon()}
              {#if "icon" in entry}<entry.icon size={18} />
              {:else if entry.kind === "delayed"}<WifiOff size={18} />
              {:else}<TriangleAlert size={18} />{/if}
            {/snippet}
            {#snippet actions()}
              {#if "href" in entry}<a class="job-button" href={entry.href}>{entry.action}</a>
              {:else if "action" in entry}<button class="job-button" type="button" disabled>{entry.action}</button>{/if}
            {/snippet}
          </StateNotice>
        </div>
      {/each}
      <div class="state-example">
        <p>{message("next.ui.jobs.statesPage.jobs-when-an-operation-stops-and")}</p>
        <StateNotice kind="interrupted" title={message("next.ui.jobs.statesPage.realignment-interrupted")}>
          {#snippet description()}{message("next.ui.jobs.statesPage.a-supported-workflow-can-reuse-steps")}{/snippet}
          {#snippet actions()}<a class="job-button" href="/next/jobs">
              {message("next.ui.jobs.statesPage.review-jobs")}
            </a>{/snippet}
        </StateNotice>
      </div>
      <div class="state-example">
        <p>{message("next.ui.jobs.statesPage.search-when-no-library-items-match")}</p>
        <StateEmpty
          title={message("next.ui.jobs.statesPage.no-matching-files-or-people")}
          description={message("next.ui.jobs.statesPage.try-a-different-name-or-part")}
        />
      </div>
      <div class="state-example">
        <p>{message("next.context.jobWithoutResult")}</p>
        <StateNotice kind="info" title={jobsText.unavailableResult}>
          {#snippet actions()}<a class="job-button" href="/next/jobs">
              {message("next.ui.jobs.jobResult.open-jobs")}
            </a>{/snippet}
        </StateNotice>
      </div>
    </div>
  </section>
</div>

<style>
  .state-example {
    display: grid;
    gap: 8px;
  }
  .state-example > p {
    margin: 0;
    color: var(--c-text-3);
    font-size: var(--fs-sm);
  }
  .problem-examples {
    display: grid;
    gap: 20px;
    margin-block-start: 20px;
  }
</style>
