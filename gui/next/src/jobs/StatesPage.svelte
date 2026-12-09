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
      context: "Adding a file from a folder that isn’t allowed",
      kind: "failed",
      icon: LockKeyhole,
      title: "WGS Extract isn’t allowed to open this folder",
      description: "It can only read folders you’ve allowed. The file hasn’t been added.",
      code: "path_not_allowed",
      action: "Review allowed folders",
      href: "/next/settings",
    },
    {
      context: "Starting a realign when the workspace disk is nearly full",
      kind: "failed",
      icon: HardDrive,
      title: "Not enough space to realign",
      description:
        "Nothing was started. Choose an allowed output folder with more free space and check the inputs again.",
      action: "Open Realign",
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
      context: "Genome viewer, when a file moved or its index is missing",
      kind: "failed",
      title: "The viewer couldn’t open a file",
      description: "If the file moved, add it from the new place. If the index is missing, review the file in Library.",
      action: "Open Library",
      href: "/next/",
    },
    {
      context: "Any task, when a required program is missing",
      kind: "info",
      icon: Package,
      title: "A program this task needs isn’t installed",
      description: "Without its required software, this task can’t start. Other tasks still work.",
      action: "See what’s missing",
      href: "/next/programs",
    },
    {
      context: "When the connection to the computer is delayed",
      kind: "delayed",
      title: jobsText.disconnected,
      description: "Job status is unknown while reconnecting.",
    },
    {
      context: "On a view-only phone, in place of Start buttons",
      kind: "info",
      icon: Eye,
      title: "This phone can view, not start jobs",
      description: "Device approval is not available in this app.",
      action: "Ask on the computer",
    },
    {
      context: "On the computer, when a paired phone asks to delete something",
      kind: "interrupted",
      icon: ShieldCheck,
      title: "A phone asks to remove reference data",
      description: "Deleting from a phone would need approval here. Phone requests are not available in this app.",
      action: "Allow once",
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
