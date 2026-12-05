<script lang="ts">
  import type { libraryPedigree } from "./pedigree.ts";

  let {
    rows,
    enabled,
    disabled,
    change,
  }: {
    rows: ReturnType<typeof libraryPedigree>;
    enabled: boolean;
    disabled: boolean;
    change: (useLibrary: boolean) => void;
  } = $props();
</script>

<section class="sheet sheet-pad pedigree" aria-label="Expected family">
  <h3>Expected family</h3>
  <label>
    <input
      type="checkbox"
      checked={enabled && Boolean(rows.length)}
      disabled={disabled || !rows.length}
      onchange={(event) => change(event.currentTarget.checked)}
    />
    Compare with family roles from your Library
  </label>
  {#if !rows.length}<p>Choose Library people to use recorded family roles.</p>{/if}
  {#if enabled && rows.length}
    <div class="preview">
      <table>
        <caption>Pedigree preview</caption>
        <thead>
          <tr>
            <th scope="col">Person</th><th scope="col">Father</th><th scope="col">Mother</th><th scope="col">
              Recorded sex
            </th>
          </tr>
        </thead>
        <tbody>
          {#each rows as row (row.record)}
            <tr>
              <th scope="row">{row.name}</th><td>{row.father ?? "Unknown (0)"}</td><td>
                {row.mother ?? "Unknown (0)"}
              </td>
              <td>{row.sex === 1 ? "Male" : row.sex === 2 ? "Female" : "Unknown (0)"}</td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
    {#if rows.some(({ father, mother }) => father || mother)}<p>
        Parent links shown here are inferred from the Library’s relationship labels.
      </p>{/if}
    <p>
      Only these Library selections are included. Unrecorded or ambiguous details stay unknown. The job uses the sample
      IDs in the files and leaves files with multiple samples out of the pedigree.
    </p>
  {/if}
</section>

<style>
  .pedigree {
    margin-block-start: 14px;
  }
  h3 {
    margin: 0 0 8px;
  }
  label {
    display: flex;
    align-items: baseline;
    gap: 8px;
  }
  input {
    margin-inline: 0;
    accent-color: var(--c-primary);
  }
  p {
    color: var(--c-text-3);
    font-size: 13px;
    margin: 6px 0 0;
  }
  .preview {
    margin-block: 10px;
    overflow-x: auto;
  }
  table {
    width: 100%;
    text-align: start;
    border-collapse: collapse;
  }
  caption {
    text-align: start;
    font-weight: 650;
  }
  th,
  td {
    padding: 5px 8px 5px 0;
    text-align: start;
    border-bottom: 1px solid var(--c-border);
    overflow-wrap: anywhere;
  }
</style>
