<script lang="ts">
  import { libraryRepairContext } from "../tools/context.ts";
  import { message, plural } from "../locale.ts";
  import { onMount } from "svelte";
  import Avatar from "../components/Avatar.svelte";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import type { GenomeFile, Person } from "../library.ts";
  import { text } from "../strings.ts";
  import InlineRepairAction from "../tools/InlineRepairAction.svelte";
  import { canInlineRepair } from "../tools/inline-repair.ts";
  import { batchText as t } from "./strings.ts";
  import { eligibleItems, groupItems, type BatchPlan } from "./plan.ts";

  let {
    plan,
    people = [],
    unassigned = [],
    close,
    submit,
  }: {
    plan: BatchPlan;
    people?: Person[];
    unassigned?: GenomeFile[];
    close: () => void;
    submit: (consent: boolean) => void;
  } = $props();
  let dialog: HTMLDialogElement;
  let cancel: HTMLButtonElement;
  let consent = $state(false);
  const quick = $derived(eligibleItems(plan));
  const decisions = $derived(plan.items.filter(({ eligibility }) => eligibility.kind === "decision"));
  const redundant = $derived(plan.items.filter(({ eligibility }) => eligibility.kind === "redundant"));
  onMount(() => {
    dialog.showModal();
    cancel.focus();
  });

  function cancelSheet(event: Event) {
    // Native dismissal restores focus before its deferred close event.
    event.preventDefault();
    close();
  }
</script>

<dialog
  class="library-dialog batch-sheet"
  bind:this={dialog}
  oncancel={cancelSheet}
  aria-labelledby="batch-title"
  aria-describedby="batch-explanation"
>
  <header><h2 id="batch-title">{plan.title}</h2></header>
  <div class="library-dialog-body">
    <p id="batch-explanation">{plan.explanation}</p>
    {#snippet groups(items: BatchPlan["items"])}
      {#each groupItems(items, plan.ungroupedLabel) as group (group.items[0].id)}
        {@const livePerson = group.person
          ? (people.find(({ id }) => id === group.person?.id) ?? group.person)
          : undefined}
        <div class="batch-group">
          <div class="batch-group-heading">
            {#if livePerson}<Avatar person={livePerson} size={64} class="batch-avatar" />{/if}
            <strong>{livePerson?.name ?? group.name}</strong>
          </div>
          <ul>
            {#each group.items as item (item.id)}
              {@const decisionDiag = item.eligibility.kind === "decision" ? item.eligibility.diagnostic : undefined}
              {@const inlineRepair =
                decisionDiag?.repair && canInlineRepair(decisionDiag.repair) ? decisionDiag.repair : undefined}
              <li>
                <span class="filename">{item.label}</span>
                {#if decisionDiag && inlineRepair}
                  <FailureNotice
                    diagnostic={decisionDiag}
                    repairContext={libraryRepairContext(decisionDiag, people, unassigned)}
                    fallback={item.eligibility.kind === "decision" ? item.eligibility.reason : undefined}
                    inline
                    actions={repairAction}
                  />
                  {#snippet repairAction()}
                    <InlineRepairAction
                      repair={inlineRepair}
                      code={decisionDiag.code}
                      origin={{ surface: "batch", people: item.person ? [item.person.name] : undefined }}
                      primary
                    />
                  {/snippet}
                {:else}
                  <span>
                    {item.eligibility.kind === "eligible" ? item.eligibility.creates : item.eligibility.reason}
                  </span>
                {/if}
                {#if item.warning}<span>{item.warning}</span>{/if}
                {#if item.savedHref}<a class="ui-button" data-size="small" href={item.savedHref} onclick={close}>
                    {t.viewResult}
                  </a>{/if}
              </li>
            {/each}
          </ul>
        </div>
      {/each}
    {/snippet}
    {@render groups(quick)}
    {#if !quick.length && plan.skippedLabel}<p>{t.noneEligible}</p>{/if}
    {#if decisions.length}
      <details open={!!plan.skippedLabel}>
        <summary>
          {plural(
            { one: "next.ui.batch.batchSheet.decision.one", other: "next.ui.batch.batchSheet.decision.other" },
            decisions.length
          )}
        </summary>
        {@render groups(decisions)}
      </details>
    {/if}
    {#if redundant.length}
      <details open={!!plan.skippedLabel}>
        <summary>
          {plan.skippedLabel ?? message("next.ui.batch.batchSheet.nothingToFix", { count: redundant.length })}
        </summary>
        {@render groups(redundant)}
      </details>
    {/if}
    {#if plan.estimates?.length}
      <dl class="estimates">
        {#each plan.estimates as estimate (estimate.label)}
          <div>
            <dt>{estimate.label}</dt>
            <dd>{estimate.value}</dd>
          </div>
        {/each}
      </dl>
    {/if}
    {#each plan.notes ?? [] as note (note)}<p>{note}</p>{/each}
    {#if plan.consent}
      <label class="batch-consent"><input type="checkbox" bind:checked={consent} />{plan.consent}</label>
    {/if}
  </div>
  <footer>
    <button class="ui-button" type="button" bind:this={cancel} onclick={close}>{text.cancel}</button>
    <button
      class="ui-button"
      data-kind="primary"
      type="button"
      disabled={!quick.length || (!!plan.consent && !consent)}
      onclick={() => {
        submit(consent);
        close();
      }}
    >
      {plural(
        { one: "next.ui.batch.batchSheet.start.one", other: "next.ui.batch.batchSheet.start.other" },
        quick.length
      )}
    </button>
  </footer>
</dialog>

<style>
  .batch-sheet {
    max-block-size: min(80dvh, 640px);
  }
  .library-dialog-body {
    max-block-size: min(55dvh, 440px);
    overflow-y: auto;
  }
  .batch-group {
    border-block-start: 1px solid var(--c-border);
    padding-block-start: 8px;
  }
  .batch-group-heading {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .batch-group-heading :global(.batch-avatar) {
    width: 22px;
    height: 22px;
    font-weight: 650;
  }
  details > .batch-group {
    margin-block-start: 8px;
  }
  ul {
    list-style: none;
    margin: 4px 0 0;
    padding: 0;
  }
  li {
    display: grid;
    gap: 2px;
    padding-block: 4px;
    overflow-wrap: anywhere;
  }
  li span + span {
    color: var(--c-text-2);
  }
  summary {
    cursor: pointer;
  }
  .estimates {
    display: grid;
    gap: 4px;
    margin: 0;
    border-block-start: 1px solid var(--c-border);
    padding-block-start: 8px;
  }
  .estimates div {
    display: flex;
    flex-wrap: wrap;
    column-gap: 12px;
  }
  .estimates dt {
    margin-inline-end: auto;
  }
  .estimates dd {
    margin: 0;
  }
  .library-dialog-body .batch-consent {
    display: flex;
    align-items: flex-start;
  }
</style>
