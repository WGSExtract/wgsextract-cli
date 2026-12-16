<script lang="ts">
  import type { LibrarySourceChoice } from "../components/library-source-picker.ts";
  import UseTypeNotice from "../components/UseTypeNotice.svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import { activeLocale, message } from "../locale.ts";
  import { disallowedForChoice, uniqueRestrictions, type UseTypeRestrictionInfo } from "../use-type.ts";
  import PathPicker from "./PathPicker.svelte";
  import RecipeChoice from "./RecipeChoice.svelte";
  import OrderValues from "./OrderValues.svelte";
  import InstalledReference from "./InstalledReference.svelte";
  import { sourceFormats } from "./context.ts";
  import { offeredChoices, type PresentedField } from "./recipes.ts";
  import { fieldType, pathField, pathPicker, type Draft } from "./schema.ts";
  import { choiceLabel } from "./recipe-copy.ts";
  let {
    field,
    idPrefix = "",
    op,
    slug,
    value,
    retainsCombinedKit,
    restriction,
    error,
    disabled,
    update,
    onChooseLibrary,
  }: {
    field: PresentedField;
    idPrefix?: string;
    op: string;
    slug?: string;
    value?: Draft;
    retainsCombinedKit?: boolean;
    restriction?: UseTypeRestrictionInfo;
    error?: string;
    disabled: boolean;
    update: (value: Draft) => void;
    onChooseLibrary?: (choice: LibrarySourceChoice) => void;
  } = $props();
  const { useType } = desktopLocation();
  const id = $derived(`${idPrefix}tool-field-${field.name}`);
  const schema = $derived(field.schema);
  const type = $derived(fieldType(schema));
  const help = $derived(field.presentation?.help ?? field.help);
  const custom = $derived(
    field.presentation?.control &&
      (field.presentation.control === "switch"
        ? type === "boolean"
        : field.presentation.control === "checklist" || field.presentation.control === "ordered"
          ? (type === "string" || type === "array") && offeredChoices(field, field.presentation, op).length
          : offeredChoices(field, field.presentation, op).length)
      ? field.presentation
      : undefined
  );
  const group = $derived(
    custom?.control === "segments" || custom?.control === "checklist" || custom?.control === "ordered"
  );
  const numeric = $derived(type === "number" || type === "integer");
  function isScalar(value: unknown): value is string | number | boolean {
    return typeof value === "string" || typeof value === "number" || typeof value === "boolean";
  }
  const placeholder = $derived(
    isScalar(schema.default) && schema.default !== ""
      ? String(schema.default)
      : schema.format === "path"
        ? message("next.ui.tools.fieldControl.absolute-path")
        : ""
  );
  const describedBy = $derived([help && `${id}-help`, error && `${id}-error`].filter(Boolean).join(" ") || undefined);
  const lines = $derived(typeof value === "string" ? value.split(/\r?\n/).filter((line) => line.trim()) : []);
  const enumOptions = $derived(
    (schema.enum ?? (type === "array" ? schema.items?.enum : undefined) ?? []).filter(isScalar)
  );
  const enumRestrictions = $derived(
    custom || !enumOptions.length
      ? []
      : uniqueRestrictions(
          enumOptions.map((option) => disallowedForChoice(op, field.name, String(option), useType(), activeLocale()))
        )
  );
  const fieldRestrictions = $derived(uniqueRestrictions([restriction, ...enumRestrictions]));
  function choose(path: string) {
    if (type !== "array") update(path);
    else if (!lines.includes(path)) update([...lines, path].join("\n"));
  }
</script>

<div class="field" class:checklist={custom?.control === "checklist"} class:switch-row={custom?.control === "switch"}>
  <div class="field-label">
    {#if group}
      <strong id={`${id}-label`}>{field.label}</strong>
    {:else}
      <label id={`${id}-label`} for={id}>
        {field.label}{#if field.required}<span aria-hidden="true">
            {message("next.ui.tools.fieldControl.required")}
          </span>{/if}
      </label>
    {/if}
    {#if help}<small id={`${id}-help`}>{help}</small>{/if}
  </div>
  <div class="control">
    {#if field.name === "ref" && (op === "reads/align" || op === "reads/realign") && schema.format === "path"}
      <InstalledReference {value} {disabled} {choose} />
    {/if}
    {#if custom}
      <RecipeChoice
        {field}
        {op}
        presentation={custom}
        {id}
        {value}
        {retainsCombinedKit}
        {disabled}
        {update}
        description={describedBy}
        invalid={Boolean(error)}
      />
    {:else if type === "boolean"}
      <select
        {id}
        aria-describedby={describedBy}
        aria-invalid={Boolean(error)}
        aria-required={field.required}
        {disabled}
        value={value === undefined ? "" : String(value)}
        onchange={(event) => update(event.currentTarget.value === "" ? "" : event.currentTarget.value === "true")}
      >
        <option value="">
          {field.required
            ? message("next.ui.tools.fieldControl.choose-an-option")
            : schema.default == null
              ? message("next.ui.tools.fieldControl.use-default")
              : message("next.ui.tools.fieldControl.default-value1", {
                  value1: schema.default
                    ? message("next.ui.tools.fieldControl.yes")
                    : message("next.ui.tools.fieldControl.no"),
                })}
        </option>
        <option value="true">{message("next.ui.tools.fieldControl.yes")}</option>
        <option value="false">{message("next.ui.tools.fieldControl.no")}</option>
      </select>
    {:else if schema.enum}
      <select
        {id}
        aria-describedby={describedBy}
        aria-invalid={Boolean(error)}
        aria-required={field.required}
        {disabled}
        value={value ?? ""}
        onchange={(event) => update(event.currentTarget.value)}
      >
        <option value="">
          {field.required
            ? message("next.ui.tools.fieldControl.choose-an-option")
            : placeholder
              ? message("next.ui.tools.fieldControl.default-value1", {
                  value1: choiceLabel(placeholder, { op, field: field.name }),
                })
              : message("next.ui.tools.fieldControl.use-default")}
        </option>
        {#each schema.enum.filter(isScalar) as option (option)}
          {@const optionBlocked = disallowedForChoice(op, field.name, String(option), useType(), activeLocale())}
          <option value={String(option)} disabled={Boolean(optionBlocked)}>
            {choiceLabel(String(option), { op, field: field.name })}
          </option>
        {/each}
      </select>
    {:else if type === "array" && schema.items?.enum?.length}
      <select
        {id}
        aria-describedby={describedBy}
        aria-invalid={Boolean(error)}
        aria-required={field.required}
        {disabled}
        multiple
        size={Math.min(5, schema.items.enum.length)}
        value={lines}
        onchange={(event) => update([...event.currentTarget.selectedOptions].map((option) => option.value).join("\n"))}
      >
        {#each schema.items.enum.filter(isScalar) as option (option)}
          {@const optionBlocked = disallowedForChoice(op, field.name, String(option), useType(), activeLocale())}
          <option value={String(option)} disabled={Boolean(optionBlocked)}>
            {choiceLabel(String(option), { op, field: field.name })}
          </option>
        {/each}
      </select>
    {:else if type === "array"}
      <textarea
        {id}
        aria-describedby={describedBy}
        aria-invalid={Boolean(error)}
        aria-required={field.required}
        {disabled}
        rows="3"
        placeholder={message("next.ui.tools.fieldControl.one-value-per-line")}
        value={String(value ?? "")}
        oninput={(event) => update(event.currentTarget.value)}></textarea>
    {:else if numeric || type === "string"}
      <input
        {id}
        aria-describedby={describedBy}
        aria-invalid={Boolean(error)}
        aria-required={field.required}
        {disabled}
        {placeholder}
        type={numeric ? "number" : "text"}
        min={schema.minimum}
        step={type === "integer" ? "1" : "any"}
        value={String(value ?? "")}
        oninput={(event) => update(event.currentTarget.value)}
      />
    {:else}
      <p {id}>{message("next.ui.tools.fieldControl.this-input-type-is-not-supported")}</p>
    {/if}
    {#if pathField(field)}
      <PathPicker
        label={field.label}
        {...pathPicker(op, field)}
        selectedPath={typeof value === "string" && type !== "array" ? value : undefined}
        formats={sourceFormats(op, field.name, slug)}
        disabled={disabled || (type === "array" && lines.length >= (schema.maxItems ?? Infinity))}
        {choose}
        {onChooseLibrary}
      />
    {/if}
    {#if field.presentation?.reorder && type === "array" && schema.items?.type === "string" && !custom}
      <OrderValues values={lines} {disabled} change={(values: string[]) => update(values.join("\n"))} />
    {/if}
    {#if fieldRestrictions.length}
      <div class="field-restriction">
        <UseTypeNotice restrictions={fieldRestrictions} compact />
      </div>
    {/if}
    {#if error}<small class="error" id={`${id}-error`}>{error}</small>{/if}
  </div>
</div>

<style>
  .field {
    display: grid;
    grid-template-columns: minmax(0, 0.62fr) minmax(0, 1fr);
    align-items: center;
    gap: 8px 18px;
    padding: 12px 0;
  }
  .field-label {
    display: grid;
    gap: 2px;
  }
  .control {
    display: flex;
    align-items: start;
    flex-wrap: wrap;
    gap: 5px 8px;
    min-width: 0;
  }
  .control small,
  .field-restriction {
    width: 100%;
  }
  .checklist {
    grid-template-columns: minmax(0, 1fr);
    align-items: start;
  }
  .switch-row .control {
    justify-content: end;
  }
  label {
    font-weight: 600;
  }
  label span,
  small {
    color: var(--c-text-3);
    font-weight: 400;
  }
  input,
  select,
  textarea {
    flex: 1;
    width: 0;
    min-width: min(125px, 100%);
    font: inherit;
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r);
    color: var(--c-text);
    background: var(--c-surface);
    min-height: var(--v2-h);
    padding: 5px 8px;
  }
  textarea {
    resize: vertical;
  }
  small {
    overflow-wrap: anywhere;
  }
  .error {
    color: var(--c-danger);
  }
  [aria-invalid="true"] {
    border-color: var(--c-danger);
  }
  @media (max-width: 650px) {
    .field {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>
