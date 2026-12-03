<script lang="ts">
  import { fieldType, type Draft, type Field } from "./schema.ts";
  let { field, value, error, disabled, update }: {
    field: Field; value?: Draft; error?: string; disabled: boolean; update: (value: Draft) => void;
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
</script>

<div class="field">
  <label for={id}>{field.label}{#if field.required}<span aria-hidden="true"> (required)</span>{/if}</label>
  {#if type === "boolean"}
    <select {id} aria-describedby={describedBy} aria-invalid={Boolean(error)} aria-required={field.required} {disabled}
      value={value === undefined ? "" : String(value)}
      onchange={(event) => update(event.currentTarget.value === "" ? "" : event.currentTarget.value === "true")}>
      <option value="">{field.required ? "Choose an option" : "Use default"}</option>
      <option value="true">Yes</option>
      <option value="false">No</option>
    </select>
  {:else if schema.enum}
    <select {id} aria-describedby={describedBy} aria-invalid={Boolean(error)} aria-required={field.required} {disabled}
      value={value ?? ""} onchange={(event) => update(event.currentTarget.value)}>
      <option value="">{field.required ? "Choose an option" : placeholder || "Use default"}</option>
      {#each schema.enum.filter((item) => item !== null) as option (option)}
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
  {#if help}<small id={`${id}-help`}>{help}</small>{/if}
  {#if error}<small class="error" id={`${id}-error`}>{error}</small>{/if}
</div>

<style>
  .field { display: grid; gap: 5px; align-content: start; min-width: 0; }
  label { font-weight: 600; }
  label span, small { color: var(--c-text-3); font-weight: 400; }
  input, select, textarea { font: inherit; border: 1px solid var(--c-border-strong); border-radius: var(--v2-r); color: var(--c-text); background: var(--c-bg); min-width: 0; min-height: var(--v2-h); padding: 5px 8px; }
  small { overflow-wrap: anywhere; }
  .error, [aria-invalid="true"] { color: var(--c-danger); }
</style>
