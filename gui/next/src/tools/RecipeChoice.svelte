<script lang="ts">
  import { activeLocale, message } from "../locale.ts";
  import { ArrowDown, ArrowUp, Plus, X } from "@lucide/svelte";
  import Segmented from "../components/Segmented.svelte";
  import UseTypeNotice from "../components/UseTypeNotice.svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import MicroarrayFormatMatrix from "../guided/MicroarrayFormatMatrix.svelte";
  import { disallowedForChoice, uniqueRestrictions } from "../use-type.ts";
  import OrderValues from "./OrderValues.svelte";
  import type { RecipeField } from "./recipe-types.ts";
  import { listValue, offeredChoices } from "./recipes.ts";
  import { choiceLabel } from "./recipe-copy.ts";
  import type { Draft, Field } from "./schema.ts";

  let {
    field,
    op,
    presentation,
    value,
    retainsCombinedKit,
    disabled,
    update,
    description,
    invalid,
    id,
  }: {
    field: Field;
    op?: string;
    presentation: RecipeField;
    value?: Draft;
    retainsCombinedKit?: boolean;
    disabled: boolean;
    update: (value: Draft) => void;
    description?: string;
    invalid: boolean;
    id: string;
  } = $props();
  const { useType } = desktopLocation();
  const choices = $derived(offeredChoices(field, presentation, op));
  const choiceRestriction = (itemValue: string) =>
    disallowedForChoice(op, field.name, itemValue, useType(), activeLocale());
  const restrictedChoices = $derived(uniqueRestrictions(choices.map((item) => choiceRestriction(item.value))));
  const defaultValue = $derived(typeof field.schema.default === "string" ? field.schema.default : "");
  const selected = $derived(typeof value === "string" ? value || defaultValue : defaultValue);
  const segmentChoices = $derived(
    choices.map((item) => ({
      ...item,
      disabled: Boolean(item.disabled || choiceRestriction(item.value)),
    }))
  );
  const segments = $derived(
    !field.required && !defaultValue
      ? [{ value: "", label: message("next.data.recipe.automatic") }, ...segmentChoices]
      : segmentChoices
  );
  const list = $derived(listValue(field, value));
  const steps = $derived(list.values.filter((value) => value !== presentation.finalExport?.value));
  const exportSelected = $derived(
    Boolean(presentation.finalExport && list.values.includes(presentation.finalExport.value))
  );
  const unused = $derived(choices.filter(({ value }) => !list.values.includes(value)));
  let addition = $state("");

  function setList(values: string[]) {
    update(values.join(list.separator));
  }

  function move(index: number, offset: number) {
    const values = [...steps];
    const current = values[index];
    const swapped = values[index + offset];
    if (current === undefined || swapped === undefined) return;
    values[index] = swapped;
    values[index + offset] = current;
    setSteps(values);
  }

  function setSteps(values: string[], includeExport = exportSelected) {
    const exportValue = presentation.finalExport?.value;
    setList(includeExport && exportValue ? [...values, exportValue] : values);
  }
</script>

{#if presentation.control === "segments" && choices.length}
  <div {id} tabindex="-1" role="group" aria-labelledby={`${id}-label`} aria-describedby={description}>
    <Segmented label={field.label} options={segments} value={selected} change={update} {disabled} />
    {#if restrictedChoices.length}<UseTypeNotice restrictions={restrictedChoices} compact />{/if}
  </div>
{:else if presentation.control === "switch"}
  <input
    {id}
    class="ui-switch"
    type="checkbox"
    {disabled}
    aria-invalid={invalid}
    aria-describedby={description}
    checked={typeof value === "boolean" ? value : field.schema.default === true}
    onchange={(event) => update(event.currentTarget.checked)}
  />
{:else if presentation.control === "select"}
  <select
    {id}
    class="tool-input"
    {disabled}
    aria-invalid={invalid}
    aria-describedby={description}
    aria-required={field.required}
    value={value ?? ""}
    onchange={(event) => update(event.currentTarget.value)}
  >
    <option value="">
      {presentation.unset ??
        (field.required
          ? message("next.ui.tools.recipeChoice.choose-an-option")
          : message("next.ui.tools.recipeChoice.automatic"))}
    </option>
    {#each choices as item (item.value)}
      <option value={item.value} disabled={Boolean(item.disabled || choiceRestriction(item.value))}>
        {item.label}
      </option>
    {/each}
  </select>
  {#if restrictedChoices.length}
    <div class="choice-restriction"><UseTypeNotice restrictions={restrictedChoices} compact /></div>
  {/if}
{:else if presentation.control === "suggest"}
  <input
    {id}
    class="tool-input"
    list={`${id}-choices`}
    {disabled}
    aria-invalid={invalid}
    aria-describedby={description}
    value={value ?? ""}
    placeholder={message("next.ui.tools.recipeChoice.use-configured-list")}
    oninput={(event) => update(event.currentTarget.value)}
  />
  <datalist id={`${id}-choices`}>
    {#each choices as item (item.value)}<option value={item.value}>{item.label}</option>{/each}
  </datalist>
{:else if presentation.control === "checklist" && presentation.matrix === "microarray"}
  <MicroarrayFormatMatrix
    {id}
    labelledBy={`${id}-label`}
    describedBy={description}
    selected={list.values}
    {retainsCombinedKit}
    {disabled}
    {invalid}
    editList={presentation.editList}
    rawValue={typeof value === "string" ? value : list.values.join(list.separator)}
    onchange={setList}
    onRawChange={update}
  />
{:else if presentation.control === "checklist"}
  <div
    class="recipe-checklist"
    class:inline={presentation.inline}
    role="group"
    aria-labelledby={`${id}-label`}
    aria-describedby={description}
  >
    {#each choices as item, index (item.value)}
      {@const itemRestriction = choiceRestriction(item.value)}
      {@const isChecked = list.values.includes(item.value)}
      <div class="choice-item" class:checked={isChecked} class:choice-unavailable={Boolean(itemRestriction)}>
        <label>
          <input
            id={index === 0 ? id : undefined}
            type="checkbox"
            disabled={disabled || (Boolean(itemRestriction) && !isChecked)}
            aria-invalid={invalid}
            checked={isChecked}
            onchange={(event) =>
              setList(
                event.currentTarget.checked
                  ? [...list.values, item.value]
                  : list.values.filter((value) => value !== item.value)
              )}
          />
          <span>
            <strong>{item.label}</strong>{#if item.help}<small>{item.help}</small>{/if}
          </span>
        </label>
        {#if itemRestriction}
          <div class="choice-item-notice"><UseTypeNotice restrictions={[itemRestriction]} compact /></div>
        {/if}
      </div>
    {/each}
    {#if presentation.editList}
      <details class="other-choices">
        <summary>{presentation.editList}</summary>
        <label for={`${id}-custom`} class="visually-hidden">
          {presentation.editList}
        </label>
        <input
          id={`${id}-custom`}
          class="tool-input"
          {disabled}
          value={value ?? list.values.join(list.separator)}
          oninput={(event) => update(event.currentTarget.value)}
        />
      </details>
    {/if}
  </div>
  {#if presentation.reorder}
    <OrderValues
      values={list.values}
      label={(value: string) =>
        choices.find((choice) => choice.value === value)?.label ?? choiceLabel(value, { op, field: field.name })}
      {disabled}
      change={setList}
    />
  {/if}
{:else if presentation.control === "ordered"}
  <div class="recipe-sequence" role="group" aria-labelledby={`${id}-label`} aria-describedby={description}>
    <ol>
      {#each steps as step, index (step)}
        {@const display = choices.find(({ value }) => value === step)}
        {@const stepLabel = display?.label ?? choiceLabel(step, { op, field: field.name })}
        {@const stepRestriction = choiceRestriction(step)}
        <li>
          <div class="step">
            <div class="step-copy">
              <strong>{stepLabel}</strong>{#if display?.help}<small>{display.help}</small>{/if}
              {#if stepRestriction}<UseTypeNotice restrictions={[stepRestriction]} compact />{/if}
            </div>
            <div class="step-actions">
              <button
                type="button"
                class="ui-button"
                data-size="small"
                disabled={disabled || index === 0}
                aria-label={message("next.ui.tools.recipeChoice.move-value1-earlier", {
                  value1: stepLabel,
                })}
                onclick={() => move(index, -1)}
              >
                <ArrowUp size={16} aria-hidden="true" />
              </button>
              <button
                type="button"
                class="ui-button"
                data-size="small"
                disabled={disabled || index === steps.length - 1}
                aria-label={message("next.ui.tools.recipeChoice.move-value1-later", { value1: stepLabel })}
                onclick={() => move(index, 1)}
              >
                <ArrowDown size={16} aria-hidden="true" />
              </button>
              <button
                type="button"
                class="ui-button"
                data-size="small"
                {disabled}
                aria-label={message("next.ui.tools.recipeChoice.remove-value1", { value1: stepLabel })}
                onclick={() => setSteps(steps.filter((value) => value !== step))}
              >
                <X size={16} aria-hidden="true" />
              </button>
            </div>
          </div>
        </li>
      {/each}
    </ol>
    <div class="step-actions">
      <select
        {id}
        class="tool-input"
        aria-label={message("next.ui.tools.recipeChoice.annotation-step-to-add")}
        bind:value={addition}
        aria-invalid={invalid}
        disabled={disabled || !unused.length}
      >
        <option value="">{message("next.ui.tools.recipeChoice.choose-a-step")}</option>
        {#each unused as item (item.value)}
          <option value={item.value} disabled={Boolean(item.disabled || choiceRestriction(item.value))}>
            {item.label}
          </option>
        {/each}
      </select>
      <button
        type="button"
        class="ui-button"
        disabled={disabled || !addition || Boolean(choiceRestriction(addition))}
        onclick={() => {
          setSteps([...steps, addition]);
          addition = "";
        }}
      >
        <Plus size={16} aria-hidden="true" />
        {message("next.ui.tools.recipeChoice.add-step")}
      </button>
    </div>
    {#if restrictedChoices.length}
      <div class="choice-restriction"><UseTypeNotice restrictions={restrictedChoices} compact /></div>
    {/if}
    {#if presentation.finalExport}
      <label class="final-export">
        <input
          type="checkbox"
          {disabled}
          checked={exportSelected}
          onchange={(event) => setSteps(steps, event.currentTarget.checked)}
        />
        <span><strong>{presentation.finalExport.label}</strong><small>{presentation.finalExport.help}</small></span>
      </label>
    {/if}
  </div>
{/if}

<style>
  .recipe-checklist,
  .recipe-sequence {
    flex: 1;
    min-width: 0;
  }
  .recipe-checklist {
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    overflow: clip;
  }
  .recipe-checklist.inline {
    display: flex;
    flex-wrap: wrap;
    align-items: stretch;
  }
  .recipe-checklist.inline .choice-item {
    border-top: 0;
    border-inline-end: 1px solid var(--c-border);
  }
  .recipe-checklist.inline .choice-item:last-child {
    border-inline-end: 0;
  }
  .recipe-checklist.inline label {
    padding: 8px 12px;
    white-space: nowrap;
  }
  .recipe-checklist.inline .other-choices {
    flex: 1 0 100%;
  }
  .recipe-checklist label {
    display: flex;
    gap: 9px;
    align-items: start;
    padding: 10px 12px;
  }
  .recipe-checklist label:focus-within {
    outline: 2px solid var(--c-primary);
    outline-offset: -2px;
  }
  .recipe-checklist .checked {
    background: var(--c-info-soft);
  }
  .recipe-checklist .choice-unavailable {
    opacity: 0.85;
  }
  .choice-restriction {
    width: 100%;
  }
  .recipe-checklist .choice-item + .choice-item,
  li + li {
    border-top: 1px solid var(--c-border);
  }
  .recipe-checklist .choice-item-notice {
    padding: 0 12px 10px 36px;
  }
  .recipe-checklist input[type="checkbox"] {
    flex: none;
    inline-size: 15px;
    block-size: 15px;
    margin: 2px 0;
    accent-color: var(--c-primary);
  }
  .other-choices {
    padding: 8px 12px;
    border-top: 1px solid var(--c-border);
  }
  .other-choices summary {
    cursor: pointer;
  }
  .other-choices .tool-input {
    margin-top: 6px;
    width: 100%;
  }
  small {
    display: block;
    color: var(--c-text-3);
  }
  ol {
    margin: 0 0 8px;
    padding-inline-start: 24px;
  }
  li {
    padding: 5px 0;
  }
  li::marker {
    color: var(--c-text-3);
    font-variant-numeric: tabular-nums;
  }
  .step {
    display: grid;
    grid-template-columns: minmax(0, 1fr) max-content;
    gap: 8px;
    align-items: center;
  }
  .step-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 4px;
    align-items: center;
  }
  .step-copy {
    min-width: 0;
    overflow-wrap: anywhere;
  }
  li .step-actions {
    flex-wrap: nowrap;
  }
  li .step-actions button {
    min-height: 26px;
    padding: 2px 5px;
  }
  .final-export {
    display: flex;
    align-items: start;
    gap: 8px;
    margin-top: 12px;
  }
  .final-export input {
    margin-top: 4px;
    accent-color: var(--c-primary);
  }
</style>
