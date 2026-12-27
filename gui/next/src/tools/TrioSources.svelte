<script lang="ts">
  import { message } from "../locale.ts";
  import FieldControl from "./FieldControl.svelte";
  import { compatibleFile, libraryChoices, sourcePath } from "./context.ts";
  import type { PresentedField } from "./recipes.ts";
  import type { Draft } from "./schema.ts";
  import type { Library } from "../library.ts";

  let {
    op = "vcf/trio",
    library,
    fields,
    roles,
    drafts,
    errors,
    reviewNotice = "",
    disabled,
    update,
  }: {
    op?: string;
    library?: Library;
    fields: PresentedField[];
    drafts: Record<string, Draft>;
    errors: Record<string, string>;
    roles: Readonly<Record<string, string>>;
    reviewNotice?: string;
    disabled: boolean;
    update: (name: string, value: Draft) => void;
  } = $props();
  const people = $derived(libraryChoices(library, null));
  // An error opens the path field; typing a path clears the error but must not close the field.
  let pathOpen = $state<Record<string, boolean>>({});
  $effect(() => {
    for (const name of Object.keys(roles)) if (errors[name]) pathOpen[name] = true;
  });
  const pair = $derived(op === "qc/segments");
  const title = $derived(
    message(pair ? "next.ui.tools.trioSources.people-to-compare" : "next.ui.tools.trioSources.family-members")
  );
  const vcfTrio = $derived(op === "vcf/trio");
  const childVcf = $derived(
    vcfTrio && typeof drafts.proband === "string" && /\.(?:bcf|vcf(?:\.(?:gz|bgz))?)$/i.test(drafts.proband)
      ? drafts.proband
      : ""
  );
  const sameVcf = $derived(Boolean(childVcf && drafts.mother === childVcf && drafts.father === childVcf));
</script>

<section class="sheet sheet-pad" aria-label={title}>
  <h3>{title}</h3>
  {#each Object.entries(roles).map(([name, label]) => ({ name, label })) as role (role.name)}
    {@const field = fields.find(({ name }) => name === role.name)}
    {#if field}
      {@const files = people.filter(({ file }) => compatibleFile(file, op, role.name))}
      {@const selected = files.find(({ file }) => sourcePath(file) === drafts[role.name])}
      <div class="role">
        <label for={`trio-${role.name}`}>{role.label}</label>
        <select
          id={`trio-${role.name}`}
          class="tool-input"
          value={selected?.file.id ?? ""}
          {disabled}
          onchange={(event) => {
            const id = event.currentTarget.value;
            const entry = files.find(({ file }) => file.id === id);
            update(role.name, entry ? (sourcePath(entry.file) ?? "") : "");
          }}
        >
          <option value="">
            {!selected && drafts[role.name]
              ? message("next.ui.tools.trioSources.file-chosen-by-path")
              : pair
                ? message("next.ui.tools.trioSources.choose-a-library-file")
                : message("next.ui.tools.trioSources.choose-value1-s-file", { value1: role.label.toLowerCase() })}
          </option>
          {#each files as entry (entry.file.id)}
            <option value={entry.file.id}>
              {entry.name} · {entry.file.name}{entry.file.build ? ` · ${entry.file.build}` : ""}
            </option>
          {/each}
        </select>
      </div>
      <details bind:open={pathOpen[role.name]}>
        <summary>
          {#if pair}
            {message("next.ui.tools.trioSources.use-a-file-outside-the-library")}
          {:else}
            {message("next.ui.tools.trioSources.use-an-allowed-file-for")} {role.label.toLowerCase()}
          {/if}
        </summary>
        {#if pair}<p>{message("next.ui.tools.trioSources.outside-file-stays-out")}</p>{/if}
        <FieldControl
          field={{ ...field, label: message("next.ui.tools.trioSources.role-file-path", { role: role.label }) }}
          {op}
          value={drafts[role.name]}
          error={errors[role.name]}
          {disabled}
          update={(value: Draft) => update(role.name, value)}
        />
      </details>
    {/if}
  {/each}
  {#if childVcf && !sameVcf}
    <button
      class="ui-button joint"
      type="button"
      {disabled}
      onclick={() => {
        update("mother", childVcf);
        update("father", childVcf);
        update("proband_sample", "");
        update("mother_sample", "");
        update("father_sample", "");
      }}
    >
      {message("next.ui.tools.trioSources.use-child-s-vcf-for-all")}
    </button>
  {/if}
  {#if reviewNotice}
    <p class="review-notice" role="status">{reviewNotice}</p>
  {/if}
  {#if vcfTrio}
    <p>
      {message("next.ui.tools.trioSources.use-three-variant-files-or-three")}
    </p>
  {/if}
</section>

<style>
  h3 {
    margin: 0 0 8px;
  }
  .role {
    display: grid;
    grid-template-columns: minmax(65px, 0.62fr) minmax(0, 1fr);
    gap: 18px;
    align-items: center;
    padding-top: 8px;
  }
  label {
    font-weight: 650;
  }
  details {
    margin: 2px 0 6px;
    border-bottom: 1px solid var(--c-border);
    padding-bottom: 6px;
  }
  summary {
    color: var(--c-text-2);
    cursor: pointer;
    font-size: 13px;
  }
  p {
    color: var(--c-text-3);
    font-size: 13px;
    margin: 8px 0 0;
  }
  .review-notice {
    color: var(--c-text-2);
  }
  .joint {
    margin-top: 6px;
  }
</style>
