<script lang="ts">
  import SexValue from "../components/SexValue.svelte";
  import { message } from "../locale.ts";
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

<section class="sheet sheet-pad pedigree" aria-label={message("next.ui.tools.libraryPedigree.expected-family")}>
  <h3>{message("next.ui.tools.libraryPedigree.expected-family")}</h3>
  <label>
    <input
      type="checkbox"
      checked={enabled && Boolean(rows.length)}
      disabled={disabled || !rows.length}
      onchange={(event) => change(event.currentTarget.checked)}
    />
    {message("next.ui.tools.libraryPedigree.compare-with-family-roles-from-your")}
  </label>
  {#if !rows.length}<p>{message("next.ui.tools.libraryPedigree.choose-library-people-to-use-recorded")}</p>{/if}
  {#if enabled && rows.length}
    <div class="preview">
      <table>
        <caption>{message("next.ui.tools.libraryPedigree.pedigree-preview")}</caption>
        <thead>
          <tr>
            <th scope="col">{message("next.ui.tools.libraryPedigree.person")}</th><th scope="col">
              {message("next.ui.tools.libraryPedigree.father")}
            </th><th scope="col">{message("next.ui.tools.libraryPedigree.mother")}</th><th scope="col">
              {message("next.ui.tools.libraryPedigree.recorded-sex")}
            </th>
          </tr>
        </thead>
        <tbody>
          {#each rows as row (row.record)}
            <tr>
              <th scope="row">{row.name}</th><td>
                {row.father ?? message("next.ui.tools.libraryPedigree.unknown")}
              </td><td>
                {row.mother ?? message("next.ui.tools.libraryPedigree.unknown")}
              </td>
              <td>
                <SexValue
                  value={row.sex === 1 ? "Male" : row.sex === 2 ? "Female" : undefined}
                  label={row.sex === 1
                    ? message("next.ui.tools.libraryPedigree.male")
                    : row.sex === 2
                      ? message("next.ui.tools.libraryPedigree.female")
                      : message("next.ui.tools.libraryPedigree.unknown")}
                />
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
    {#if rows.some(({ father, mother }) => father || mother)}<p>
        {message("next.ui.tools.libraryPedigree.parent-links-shown-here-are-inferred")}
      </p>{/if}
    <p>
      {message("next.ui.tools.libraryPedigree.only-these-library-selections-are-included")}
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
