<script lang="ts">
  import ActionMenu from "../components/ActionMenu.svelte";
  import { untrack } from "svelte";
  import type { Job } from "../jobs/api.ts";
  import type { JobsStore } from "../jobs/store.svelte.ts";
  import { jobsText as j } from "../jobs/text.ts";
  import { message } from "../locale.ts";
  import type { UseTypeRestrictionInfo } from "../use-type.ts";
  import type { DownloadSelection, GnomadRelease, ResourceID } from "./api.ts";
  import type { DataBuildState, DataRow } from "./data-rows.ts";
  import ResourceRemovalDialog from "./ResourceRemovalDialog.svelte";
  import ResourceAction from "./ResourceAction.svelte";
  import type { ResourceActionFeedback, ResourceRemovalConfirmation } from "./resource-action.ts";
  import { jobHref } from "../jobs/format.ts";
  import type { resourceText } from "./resource-text.ts";
  import { referenceText as t } from "./strings.ts";
  import VepCache from "./VepCache.svelte";

  let {
    row,
    library,
    canDownload,
    canRemove,
    busy,
    stopping,
    store,
    copy: r,
    restriction,
    selectedBuild: controlledBuild,
    onSelectBuild,
    selectedRelease: controlledRelease,
    onSelectRelease,
    review,
    changed,
    stopTransfer,
  }: {
    row: DataRow;
    library: string;
    canDownload: boolean;
    canRemove: boolean;
    busy: boolean;
    stopping?: string;
    store: JobsStore;
    copy: ReturnType<typeof resourceText>;
    restriction?: UseTypeRestrictionInfo;
    selectedBuild?: "hg38" | "hg19";
    onSelectBuild?: (build: "hg38" | "hg19") => void;
    selectedRelease?: GnomadRelease;
    onSelectRelease?: (release: GnomadRelease) => void;
    review: (item: DownloadSelection) => void;
    changed: () => void;
    stopTransfer: (job: Job) => void;
  } = $props();

  let confirming = $state<ResourceRemovalConfirmation>();

  function confirmRemoval(next: ResourceRemovalConfirmation) {
    confirming = next;
  }

  let feedback = $state<ResourceActionFeedback>({ message: "", error: "" });

  function showFeedback(next: ResourceActionFeedback) {
    feedback = next;
  }

  let localBuild = $state<"hg38" | "hg19">("hg38");
  const selectedBuild = $derived(controlledBuild ?? localBuild);
  let localRelease = $state<GnomadRelease>(
    untrack(() => (row.kind === "annotation" && row.installedRelease === "4.1" ? "4.1" : "2.1.1"))
  );
  const selectedRelease = $derived(controlledRelease ?? localRelease);
  const downloadBlocked = $derived(!canDownload || busy || Boolean(restriction));

  function chooseBuild(next: "hg38" | "hg19") {
    localBuild = next;
    onSelectBuild?.(next);
  }

  function chooseRelease(next: GnomadRelease) {
    localRelease = next;
    onSelectRelease?.(next);
  }

  function managedRowOptions(
    buildKey?: string,
    releaseKey?: GnomadRelease
  ): Record<string, string | boolean> | undefined {
    if (buildKey) return { build: buildKey };
    if (releaseKey) return { release: releaseKey };
    return undefined;
  }

  const installLabel = $derived(message("next.references.installAction"));
  const verifyLabel = $derived(message("next.references.verifyAction"));
  const removeLabel = $derived(message("next.references.removeAction"));
</script>

{#snippet multiVerify(
  resourceId: ResourceID,
  name: string,
  builds: DataBuildState[],
  close: () => void,
  release?: GnomadRelease
)}
  {#each builds as item (item.buildKey)}
    {#if item.state !== "missing"}
      <ResourceAction
        menuItem
        {close}
        onFeedback={showFeedback}
        onConfirm={confirmRemoval}
        action="verify"
        variant="quiet"
        copy={r}
        label={release ? `${name} · v${release} · ${item.buildLabel}` : `${name} · ${item.buildLabel}`}
        buttonLabel={release ? `${verifyLabel} v${release} ${item.buildLabel}` : `${verifyLabel} ${item.buildLabel}`}
        selection={{
          resource: resourceId,
          expected: library,
          options: release ? { build: item.buildKey, release } : { build: item.buildKey },
        }}
        {changed}
      />
    {/if}
  {/each}
{/snippet}

{#snippet multiVerifyRemove(
  resourceId: ResourceID,
  name: string,
  builds: DataBuildState[],
  present: boolean,
  includeRemove = true,
  onUpdate?: () => void
)}
  {#if present}
    <ActionMenu label={t.actionsFor(row.name)} iconOnly>
      {#snippet children(close: () => void)}
        <div class="action-secondary">
          {#if onUpdate}
            <button
              type="button"
              role="menuitem"
              class="action-quiet"
              disabled={downloadBlocked}
              aria-label={r.update(name)}
              onclick={() => {
                close();
                onUpdate();
              }}
            >
              {r.updateAction}
            </button>
          {/if}
          {@render multiVerify(resourceId, name, builds, close)}
          {#if includeRemove && canRemove}
            <ResourceAction
              menuItem
              {close}
              onFeedback={showFeedback}
              onConfirm={confirmRemoval}
              action="remove"
              variant="quiet"
              copy={r}
              label={name}
              buttonLabel={removeLabel}
              selection={{ resource: resourceId, expected: library }}
              {changed}
            />
          {/if}
        </div>
      {/snippet}
    </ActionMenu>
  {/if}
{/snippet}

<div class="ref-action-stack">
  {#if row.activeJob}
    {@const activeJob = row.activeJob}
    <div class="action-primary">
      <button
        class="utility-button"
        type="button"
        disabled={store.disconnected || !!activeJob.cancel_requested || !!stopping}
        onclick={() => stopTransfer(activeJob)}
      >
        {j.stop}
      </button>
    </div>
  {:else if row.kind === "bootstrap"}
    {#if row.state !== "installed"}
      {@const isUpdate = row.state === "update"}
      <div class="action-primary">
        <button
          type="button"
          class="utility-button"
          disabled={downloadBlocked}
          aria-label={isUpdate ? r.update(row.name) : r.install(row.name)}
          onclick={() => review({ kind: "resource", id: "bootstrap", label: row.name })}
        >
          {isUpdate ? r.updateAction : installLabel}
        </button>
      </div>
    {:else}
      <div class="action-primary">
        <button type="button" class="utility-button" disabled aria-label={`${row.name}: ${r.requiredTag}`}>
          {r.requiredTag}
        </button>
      </div>
    {/if}
    {#if row.state === "installed" || row.state === "update"}
      <ActionMenu label={t.actionsFor(row.name)} iconOnly>
        {#snippet children(close: () => void)}
          <div class="action-secondary">
            <ResourceAction
              menuItem
              {close}
              onFeedback={showFeedback}
              onConfirm={confirmRemoval}
              action="verify"
              variant="quiet"
              copy={r}
              label={row.name}
              buttonLabel={verifyLabel}
              selection={{ resource: "bootstrap", expected: library }}
              {changed}
            />
          </div>
        {/snippet}
      </ActionMenu>
    {/if}
  {:else if row.kind === "managed"}
    {@const managedRow = row}
    {@const present = managedRow.builds.some((item) => item.state !== "missing")}
    {@const allInstalled =
      managedRow.builds.length > 0 && managedRow.builds.every((item) => item.state === "installed")}
    {@const isUpdate = managedRow.state === "update"}
    {@const managedOptions = managedRowOptions(managedRow.buildKey, managedRow.releaseKey)}
    {@const managedSelection = {
      resource: managedRow.resourceId,
      expected: library,
      ...(managedOptions ? { options: managedOptions } : {}),
    }}
    {@const reviewManaged = () =>
      review({
        kind: "resource",
        id: managedRow.resourceId,
        label: managedRow.name,
        options: managedOptions,
        note: managedRow.releaseKey === "4.1" ? r.gnomad41Note : managedRow.note,
      })}
    {#if !allInstalled || isUpdate}
      <div class="action-primary">
        <button
          type="button"
          class="utility-button"
          disabled={downloadBlocked}
          aria-label={isUpdate ? r.update(managedRow.name) : r.install(managedRow.name)}
          onclick={reviewManaged}
        >
          {isUpdate ? r.updateAction : installLabel}
        </button>
      </div>
    {:else if canRemove}
      <div class="action-primary">
        <ResourceAction
          onFeedback={showFeedback}
          onConfirm={confirmRemoval}
          action="remove"
          copy={r}
          label={managedRow.name}
          buttonLabel={removeLabel}
          selection={managedSelection}
          {changed}
        />
      </div>
    {/if}
    {#if managedRow.scope === "multi"}
      {@render multiVerifyRemove(
        managedRow.resourceId,
        managedRow.name,
        managedRow.builds,
        present,
        !allInstalled,
        allInstalled ? reviewManaged : undefined
      )}
    {:else if present}
      <ActionMenu label={t.actionsFor(managedRow.name)} iconOnly>
        {#snippet children(close: () => void)}
          <div class="action-secondary">
            {#if allInstalled}
              <button
                type="button"
                role="menuitem"
                class="action-quiet"
                disabled={downloadBlocked}
                aria-label={r.update(managedRow.name)}
                onclick={() => {
                  close();
                  reviewManaged();
                }}
              >
                {r.updateAction}
              </button>
            {/if}
            <ResourceAction
              menuItem
              {close}
              onFeedback={showFeedback}
              onConfirm={confirmRemoval}
              action="verify"
              variant="quiet"
              copy={r}
              label={managedRow.name}
              buttonLabel={verifyLabel}
              selection={managedSelection}
              {changed}
            />
            {#if !allInstalled && canRemove}
              <ResourceAction
                menuItem
                {close}
                onFeedback={showFeedback}
                onConfirm={confirmRemoval}
                action="remove"
                variant="quiet"
                copy={r}
                label={managedRow.name}
                buttonLabel={removeLabel}
                selection={managedSelection}
                {changed}
              />
            {/if}
          </div>
        {/snippet}
      </ActionMenu>
    {/if}
  {:else if row.kind === "ancestry"}
    {@const reviewAncestry = () => review({ kind: "resource", id: "ancestry", label: row.name })}
    {@const isUpdate = row.state === "update"}
    {#if row.state === "missing" || isUpdate}
      <div class="action-primary">
        <button
          type="button"
          class="utility-button"
          disabled={downloadBlocked}
          aria-label={isUpdate ? r.update(row.name) : r.install(row.name)}
          onclick={reviewAncestry}
        >
          {isUpdate ? r.updateAction : installLabel}
        </button>
      </div>
    {:else if canRemove}
      <div class="action-primary">
        <ResourceAction
          onFeedback={showFeedback}
          onConfirm={confirmRemoval}
          action="remove"
          copy={r}
          label={row.name}
          buttonLabel={removeLabel}
          selection={{ resource: "ancestry", expected: library }}
          {changed}
        />
      </div>
    {/if}
    {#if row.state === "installed" || row.state === "update"}
      <ActionMenu label={t.actionsFor(row.name)} iconOnly>
        {#snippet children(close: () => void)}
          <div class="action-secondary">
            <button
              type="button"
              role="menuitem"
              class="action-quiet"
              disabled={downloadBlocked}
              aria-label={r.update(row.name)}
              onclick={() => {
                close();
                reviewAncestry();
              }}
            >
              {r.updateAction}
            </button>
            <ResourceAction
              menuItem
              {close}
              onFeedback={showFeedback}
              onConfirm={confirmRemoval}
              action="verify"
              variant="quiet"
              copy={r}
              label={row.name}
              buttonLabel={verifyLabel}
              selection={{ resource: "ancestry", expected: library }}
              {changed}
            />
          </div>
        {/snippet}
      </ActionMenu>
    {/if}
  {:else if row.kind === "vep"}
    {#if row.manageable}
      <details class="vep-inline">
        <summary>{t.manageVep}</summary>
        <div class="vep-panel">
          <VepCache cache={row.cache} copy={r} {canDownload} {canRemove} {busy} {review} {changed} />
        </div>
      </details>
    {/if}
  {:else if row.kind === "annotation" && row.resourceId}
    {@const resourceId = row.resourceId}
    {@const present = row.builds.some((item) => item.state !== "missing")}
    {#if row.mode === "build-select"}
      {@const buildEntry = row.builds.find((item) => item.buildKey === selectedBuild)}
      {@const buildPresent = Boolean(buildEntry && buildEntry.state !== "missing")}
      {@const buildLabel = t.buildLabel[selectedBuild] ?? selectedBuild}
      {@const targetLabel = `${row.name} · ${buildLabel}`}
      {@const buildSelection = { resource: resourceId, expected: library, options: { build: selectedBuild } }}
      {@const reviewBuild = () =>
        review({
          kind: "resource",
          id: resourceId,
          label: targetLabel,
          options: { build: selectedBuild },
          note: row.note,
        })}
      <div class="action-primary">
        <select
          class="inline-select"
          aria-label={r.buildFor(row.name)}
          value={selectedBuild}
          onchange={(event) => chooseBuild(event.currentTarget.value === "hg19" ? "hg19" : "hg38")}
        >
          <option value="hg38">{t.buildLabel.hg38}</option>
          <option value="hg19">{t.buildLabel.hg19}</option>
        </select>
        {#if !buildPresent}
          <button
            type="button"
            class="utility-button"
            disabled={downloadBlocked}
            aria-label={r.install(targetLabel)}
            onclick={reviewBuild}
          >
            {installLabel}
          </button>
        {:else if canRemove}
          <ResourceAction
            onFeedback={showFeedback}
            onConfirm={confirmRemoval}
            action="remove"
            copy={r}
            label={targetLabel}
            buttonLabel={removeLabel}
            selection={buildSelection}
            {changed}
          />
        {/if}
      </div>
      {#if buildPresent}
        <ActionMenu label={t.actionsFor(row.name)} iconOnly>
          {#snippet children(close: () => void)}
            <div class="action-secondary">
              <button
                type="button"
                role="menuitem"
                class="action-quiet"
                disabled={downloadBlocked}
                aria-label={r.update(targetLabel)}
                onclick={() => {
                  close();
                  reviewBuild();
                }}
              >
                {r.updateAction}
              </button>
              <ResourceAction
                menuItem
                {close}
                onFeedback={showFeedback}
                onConfirm={confirmRemoval}
                action="verify"
                variant="quiet"
                copy={r}
                label={targetLabel}
                buttonLabel={verifyLabel}
                selection={buildSelection}
                {changed}
              />
            </div>
          {/snippet}
        </ActionMenu>
      {/if}
    {:else if row.mode === "release-select"}
      {@const targetLabel = `${row.name} · v${selectedRelease}`}
      {@const releaseBuilds = row.releases?.[selectedRelease] ?? []}
      {@const releasePresent = releaseBuilds.some((item) => item.state !== "missing")}
      {@const releaseSelection = { resource: resourceId, expected: library, options: { release: selectedRelease } }}
      {@const reviewRelease = () =>
        review({
          kind: "resource",
          id: resourceId,
          label: targetLabel,
          options: { release: selectedRelease },
          note: selectedRelease === "4.1" ? r.gnomad41Note : row.note,
        })}
      <div class="action-primary">
        <select
          class="inline-select"
          aria-label={r.releaseFor(row.name)}
          value={selectedRelease}
          onchange={(event) => chooseRelease(event.currentTarget.value === "4.1" ? "4.1" : "2.1.1")}
        >
          <option value="2.1.1">{r.gnomad211}</option>
          <option value="4.1">{r.gnomad41}</option>
        </select>
        {#if !releasePresent}
          <button
            type="button"
            class="utility-button"
            disabled={downloadBlocked}
            aria-label={r.install(targetLabel)}
            onclick={reviewRelease}
          >
            {installLabel}
          </button>
        {:else if canRemove}
          <ResourceAction
            onFeedback={showFeedback}
            onConfirm={confirmRemoval}
            action="remove"
            copy={r}
            label={targetLabel}
            buttonLabel={removeLabel}
            selection={releaseSelection}
            {changed}
          />
        {/if}
      </div>
      {#if releasePresent}
        <ActionMenu label={t.actionsFor(row.name)} iconOnly>
          {#snippet children(close: () => void)}
            <div class="action-secondary">
              <button
                type="button"
                role="menuitem"
                class="action-quiet"
                disabled={downloadBlocked}
                aria-label={r.update(targetLabel)}
                onclick={() => {
                  close();
                  reviewRelease();
                }}
              >
                {r.updateAction}
              </button>
              {@render multiVerify(resourceId, row.name, releaseBuilds, close, selectedRelease)}
            </div>
          {/snippet}
        </ActionMenu>
      {/if}
    {:else if row.mode === "single"}
      {@const reviewSingle = () => review({ kind: "resource", id: resourceId, label: row.name, note: row.note })}
      {#if !present}
        <div class="action-primary">
          <button
            type="button"
            class="utility-button"
            disabled={downloadBlocked}
            aria-label={r.install(row.name)}
            onclick={reviewSingle}
          >
            {installLabel}
          </button>
        </div>
      {:else if canRemove}
        <div class="action-primary">
          <ResourceAction
            onFeedback={showFeedback}
            onConfirm={confirmRemoval}
            action="remove"
            copy={r}
            label={row.name}
            buttonLabel={removeLabel}
            selection={{ resource: resourceId, expected: library }}
            {changed}
          />
        </div>
      {/if}
      {#if present}
        <ActionMenu label={t.actionsFor(row.name)} iconOnly>
          {#snippet children(close: () => void)}
            <div class="action-secondary">
              <button
                type="button"
                role="menuitem"
                class="action-quiet"
                disabled={downloadBlocked}
                aria-label={r.update(row.name)}
                onclick={() => {
                  close();
                  reviewSingle();
                }}
              >
                {r.updateAction}
              </button>
              <ResourceAction
                menuItem
                {close}
                onFeedback={showFeedback}
                onConfirm={confirmRemoval}
                action="verify"
                variant="quiet"
                copy={r}
                label={row.name}
                buttonLabel={verifyLabel}
                selection={{ resource: resourceId, expected: library }}
                {changed}
              />
            </div>
          {/snippet}
        </ActionMenu>
      {/if}
    {:else}
      {@const allInstalled = row.builds.length > 0 && row.builds.every((item) => item.state === "installed")}
      {@const reviewMulti = () => review({ kind: "resource", id: resourceId, label: row.name, note: row.note })}
      {#if !allInstalled}
        <div class="action-primary">
          <button
            type="button"
            class="utility-button"
            disabled={downloadBlocked}
            aria-label={r.install(row.name)}
            onclick={reviewMulti}
          >
            {installLabel}
          </button>
        </div>
      {:else if canRemove}
        <div class="action-primary">
          <ResourceAction
            onFeedback={showFeedback}
            onConfirm={confirmRemoval}
            action="remove"
            copy={r}
            label={row.name}
            buttonLabel={removeLabel}
            selection={{ resource: resourceId, expected: library }}
            {changed}
          />
        </div>
      {/if}
      {@render multiVerifyRemove(
        resourceId,
        row.name,
        row.builds,
        present,
        !allInstalled,
        allInstalled ? reviewMulti : undefined
      )}
    {/if}
  {/if}
  {#if feedback.message}
    <small class="resource-feedback" role="status">
      {feedback.message}
      {#if feedback.job}<a class="ui-button" data-size="small" href={jobHref(feedback.job)}>{r.result}</a>{/if}
    </small>
  {/if}
  {#if feedback.error}<small class="resource-feedback" role="alert">{feedback.error}</small>{/if}
</div>

<ResourceRemovalDialog confirmation={confirming} copy={r} onClose={() => (confirming = undefined)} />

<style>
  .ref-action-stack {
    flex-direction: row;
    flex-wrap: wrap;
    align-items: center;
    justify-content: flex-end;
  }
  .resource-feedback {
    display: inline-flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    text-align: start;
  }
  .action-secondary {
    flex-direction: column;
    align-items: stretch;
  }
  @media (max-width: 720px) {
    .ref-action-stack {
      justify-content: flex-start;
    }
  }
  .inline-select {
    max-inline-size: 100%;
    font-size: var(--fs-xs);
    padding: 4px 6px;
  }
  .vep-inline {
    inline-size: 100%;
  }
  .vep-inline > summary {
    cursor: pointer;
    color: var(--c-primary);
    font-weight: 600;
    font-size: var(--fs-sm);
    white-space: nowrap;
  }
  .vep-inline > summary:hover {
    text-decoration: underline;
  }
  .vep-panel {
    margin-top: 8px;
    padding-top: 8px;
    border-top: 1px solid var(--c-border);
    text-align: start;
  }
</style>
