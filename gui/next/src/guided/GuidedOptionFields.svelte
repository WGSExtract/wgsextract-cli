<script lang="ts">
  import UseTypeNotice from "../components/UseTypeNotice.svelte";
  import { message } from "../locale.ts";
  import FieldControl from "../tools/FieldControl.svelte";
  import { formText } from "../tools/form-text.ts";
  import type { Draft } from "../tools/schema.ts";
  import type { GuidedOptions } from "./guided-options.svelte.ts";

  let {
    options,
    drafts,
    disabled = false,
    update,
  }: {
    options: GuidedOptions;
    drafts: Readonly<Record<string, Draft>>;
    disabled?: boolean;
    update: (name: string, value: Draft) => void;
  } = $props();
  const id = $props.id();
</script>

{#if options.status === "loading"}
  <p role="status">{formText.loadingToolOptions}</p>
{:else if options.status === "error"}
  <p role="alert">{formText.couldNotLoadThisTool}</p>
  <button type="button" class="ui-button" onclick={() => options.retry()}>{formText.tryAgain}</button>
{:else if options.status === "missing"}
  <p role="status">{message("next.ui.guided.guidedRun.this-operation-isn-t-available-on")}</p>
{:else if options.fields.length}
  {#if options.opRestrictions?.length}
    <UseTypeNotice restrictions={options.opRestrictions} />
  {/if}
  <div class="sheet sheet-pad sheet-rows guided-option-fields">
    {#each options.fields as field (field.name)}
      <FieldControl
        {field}
        idPrefix={`${id}-`}
        op={options.op}
        value={drafts[field.name]}
        restriction={options.restrictions?.[field.name]}
        error={options.errors?.[field.name]}
        {disabled}
        update={(value: Draft) => update(field.name, value)}
      />
    {/each}
  </div>
{/if}

<style>
  .guided-option-fields {
    margin-block: var(--sp-3);
  }
</style>
