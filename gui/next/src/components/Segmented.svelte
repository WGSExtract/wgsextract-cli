<script lang="ts" generics="Value extends string">
  let {
    label,
    options,
    value,
    change,
    disabled = false,
  }: {
    label: string;
    options: ReadonlyArray<{ value: Value; label: string; disabled?: boolean }>;
    value: Value;
    change: (choice: Value) => void;
    disabled?: boolean;
  } = $props();
  const name = $props.id();
</script>

<fieldset class="segmented" {disabled}>
  <legend class="visually-hidden">{label}</legend>
  {#each options as option (option.value)}
    <label>
      <input
        class="visually-hidden"
        type="radio"
        {name}
        value={option.value}
        checked={option.value === value}
        disabled={option.disabled}
        onchange={() => change(option.value)}
      />
      <span>{option.label}</span>
    </label>
  {/each}
</fieldset>
