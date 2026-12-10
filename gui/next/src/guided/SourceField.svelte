<script lang="ts">
  import type { Snippet } from "svelte";
  import { message } from "../locale.ts";
  import type { Person } from "../library.ts";
  import { fileIssue } from "../routes/library/model.ts";
  import { localPath } from "./operations.ts";
  import SourceSummary from "./SourceSummary.svelte";

  let {
    person,
    input = $bindable(),
    accepts,
    hint,
    label = "Made from",
    manualHref,
    regionLabel,
    unavailable,
    children,
  }: {
    person?: Person;
    input: string;
    accepts: (path: string) => boolean;
    hint: string;
    label?: string;
    manualHref?: string;
    regionLabel: string;
    unavailable?: string;
    children?: Snippet;
  } = $props();
  const labelId = $props.id();
  const candidates = $derived(
    (person?.files ?? []).filter(
      (file) => file.path && localPath(file.path) && file.status === "ready" && accepts(file.path)
    )
  );
  const selected = $derived(candidates.find((file) => file.path === input));
</script>

<section class="sheet sheet-pad guided-source-card" aria-label={regionLabel}>
  {#if unavailable}<p>{unavailable}</p>{/if}
  {#if person}
    {#if selected}<SourceSummary file={selected} {label} />{/if}
    {#if candidates.length > 1 || !selected || manualHref}
      <details class="guided-source-change">
        <summary>{message("next.ui.guided.sourceField.change-source")}</summary>
        {#if candidates.length > 1 || (!selected && candidates.length)}
          <fieldset class="sheet guided-choices">
            <legend class="visually-hidden">{message("next.ui.guided.sourceField.assigned-files")}</legend>
            {#each candidates as file (file.id)}
              <label class="guided-choice">
                <input
                  type="radio"
                  name={`${labelId}-source`}
                  value={file.path}
                  checked={file === selected}
                  onchange={() => {
                    if (file.path) input = file.path;
                  }}
                />
                <span class="choice-copy">
                  <strong>{file.tag} · {file.name}</strong>{#if fileIssue(file)}<small>{fileIssue(file)}</small>{/if}
                </span>
              </label>
            {/each}
          </fieldset>
        {/if}
        {#if manualHref}<a class="ui-button" data-size="small" href={manualHref}>
            {message("next.ui.guided.sourceField.use-a-different-file")}
          </a>{/if}
      </details>
    {/if}
  {:else}
    <div class="guided-source">
      <label for={`${labelId}-path`}>{label}</label>
      <input
        id={`${labelId}-path`}
        type="text"
        bind:value={input}
        placeholder={hint}
        spellcheck="false"
        autocomplete="off"
        aria-invalid={Boolean(input && (!localPath(input) || !accepts(input)))}
      />
    </div>
  {/if}
  {@render children?.()}
</section>
