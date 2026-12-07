<script lang="ts">
  import { message } from "../locale.ts";
  import FieldControl from "./FieldControl.svelte";
  import ModeChooser from "./ModeChooser.svelte";
  import { compatibleFile, libraryChoices, sourcePath } from "./context.ts";
  import type { Library } from "../library.ts";
  import type { PresentedField } from "./recipes.ts";
  import type { Draft } from "./schema.ts";

  let {
    field,
    library,
    person,
    primary,
    value,
    error,
    paired,
    disabled,
    update,
    change,
  }: {
    field: PresentedField;
    library?: Library;
    person: string | null;
    primary?: string;
    value?: Draft;
    error?: string;
    paired: boolean;
    disabled: boolean;
    update: (value: Draft) => void;
    change: (paired: boolean) => void;
  } = $props();
  const options = $derived([
    { value: "single", label: message("next.recipe.singleEnd") },
    { value: "paired", label: message("next.recipe.pairedEnd") },
  ]);
  const files = $derived(
    libraryChoices(library, person || null).filter(
      (entry) =>
        (person === null || entry.person === person) &&
        entry.file.id !== primary &&
        compatibleFile(entry.file, "reads/align", "r2")
    )
  );
</script>

<section class="sheet sheet-pad" aria-label={message("next.recipe.readLayout")}>
  <ModeChooser
    label={message("next.recipe.readLayout")}
    {options}
    value={paired ? "paired" : "single"}
    {disabled}
    change={(value) => change(value === "paired")}
  />
  {#if paired}
    {#if files.length}
      <label class="mate">
        {message("next.recipe.libraryMate")}
        <select
          class="tool-input"
          {disabled}
          value={files.find(({ file }) => sourcePath(file) === value)?.file.id ?? ""}
          onchange={(event) => {
            const entry = files.find(({ file }) => file.id === event.currentTarget.value);
            update(entry ? (sourcePath(entry.file) ?? "") : "");
          }}
        >
          <option value="">{message("next.recipe.chooseMate")}</option>
          {#each files as item (item.file.id)}<option value={item.file.id}>{item.file.name}</option>{/each}
        </select>
      </label>
    {/if}
    <FieldControl {field} op="reads/align" {value} {error} {disabled} {update} />
  {/if}
</section>

<style>
  .mate {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px 10px;
    margin-top: var(--sp-2);
  }
</style>
