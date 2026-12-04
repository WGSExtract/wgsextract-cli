<script lang="ts">
  import PathPicker from "./PathPicker.svelte";
  import { sourceFormats } from "./context.ts";
  import { fieldType, pathField, pickerMode, type Draft, type Field } from "./schema.ts";
  let { field, op, value, error, disabled, update }: {
    field: Field; op: string; value?: Draft; error?: string; disabled: boolean; update: (value: Draft) => void;
  } = $props();
  const id = $derived(`tool-field-${field.name}`);
  const schema = $derived(field.schema);
  const type = $derived(fieldType(schema));
  const help = $derived(schema["x-ui-help"] ?? schema.description);
  const numeric = $derived(type === "number" || type === "integer");
  const placeholder = $derived(
    schema.default !== undefined && schema.default !== null && schema.default !== ""
      ? String(schema.default) : schema.format === "path" ? "Absolute path on this computer" : "",
  );
  const describedBy = $derived([help && `${id}-help`, error && `${id}-error`].filter(Boolean).join(" ") || undefined);
  const lines = $derived(typeof value === "string" ? value.split(/\r?\n/).filter((line) => line.trim()) : []);
  function choose(path: string) {
    if (type !== "array") update(path);
    else if (!lines.includes(path)) update([...lines, path].join("\n"));
  }
</script>

<div class="field">
  <div class="field-label">
    <label for={id}>{field.label}{#if field.required}<span aria-hidden="true"> (required)</span>{/if}</label>
    {#if help}<small id={`${id}-help`}>{help}</small>{/if}
  </div>
  <div class="control">
  {#if type === "boolean"}
    <select {id} aria-describedby={describedBy} aria-invalid={Boolean(error)} aria-required={field.required} {disabled}
      value={value === undefined ? "" : String(value)}
      onchange={(event) => update(event.currentTarget.value === "" ? "" : event.currentTarget.value === "true")}>
      <option value="">{field.required ? "Choose an option" : schema.default == null ? "Use default" : `Default (${schema.default ? "Yes" : "No"})`}</option>
      <option value="true">Yes</option>
      <option value="false">No</option>
    </select>
  {:else if schema.enum}
    <select {id} aria-describedby={describedBy} aria-invalid={Boolean(error)} aria-required={field.required} {disabled}
      value={value ?? ""} onchange={(event) => update(event.currentTarget.value)}>
      <option value="">{field.required ? "Choose an option" : placeholder ? `Default (${placeholder})` : "Use default"}</option>
      {#each schema.enum.filter((item) => item !== null) as option (option)}
        <option value={String(option)}>{String(option)}</option>
      {/each}
    </select>
  {:else if type === "array" && schema.items?.enum?.length}
    <select {id} aria-describedby={describedBy} aria-invalid={Boolean(error)} aria-required={field.required} {disabled}
      multiple size={Math.min(5, schema.items.enum.length)} value={lines}
      onchange={(event) => update([...event.currentTarget.selectedOptions].map((option) => option.value).join("\n"))}>
      {#each schema.items.enum.filter((item) => item !== null) as option (option)}
        <option value={String(option)}>{String(option)}</option>
      {/each}
    </select>
  {:else if type === "array"}
    <textarea {id} aria-describedby={describedBy} aria-invalid={Boolean(error)} aria-required={field.required} {disabled}
      rows="3" placeholder="One value per line" value={String(value ?? "")}
      oninput={(event) => update(event.currentTarget.value)}></textarea>
  {:else if numeric || type === "string"}
    <input {id} aria-describedby={describedBy} aria-invalid={Boolean(error)} aria-required={field.required} {disabled} {placeholder}
      type={numeric ? "number" : "text"} min={schema.minimum} step={type === "integer" ? "1" : "any"}
      value={String(value ?? "")} oninput={(event) => update(event.currentTarget.value)} />
  {:else}
    <p id={id}>This input type is not supported by this version of the desktop app.</p>
  {/if}
    {#if pathField(field)}
      <PathPicker label={field.label} mode={pickerMode(field)} reference={["ref", "input_ref"].includes(field.name)}
        formats={sourceFormats(op, field.name)} disabled={disabled || (type === "array" && lines.length >= (schema.maxItems ?? Infinity))} {choose} />
    {/if}
    {#if error}<small class="error" id={`${id}-error`}>{error}</small>{/if}
  </div>
</div>

<style>
  .field { display: grid; grid-template-columns: minmax(0, .9fr) minmax(0, 1fr); align-items: start; gap: 8px 18px; padding: 10px 0; }
  .field-label { display: grid; gap: 2px; }
  .control { display: flex; align-items: start; flex-wrap: wrap; gap: 5px 8px; min-width: 0; }
  .control small { width: 100%; }
  label { font-weight: 600; }
  label span, small { color: var(--c-text-3); font-weight: 400; }
  input, select, textarea { flex: 1; width: 0; min-width: min(125px, 100%); font: inherit; border: 1px solid var(--c-border-strong); border-radius: var(--v2-r); color: var(--c-text); background: var(--c-surface); min-height: var(--v2-h); padding: 5px 8px; }
  textarea { resize: vertical; }
  small { overflow-wrap: anywhere; }
  .error { color: var(--c-danger); }
  [aria-invalid="true"] { border-color: var(--c-danger); }
  @media (max-width: 1050px) { .field { grid-template-columns: minmax(0, 1fr); } }
</style>
