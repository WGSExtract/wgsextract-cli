<script lang="ts">
  import { message } from "../locale.ts";
  import { useLibraryCatalog } from "../library-catalog-context.ts";
  import { ArrowDown, ArrowUp } from "@lucide/svelte";
  import Avatar from "../components/Avatar.svelte";
  import type { Library } from "../library.ts";
  import PathPicker from "./PathPicker.svelte";
  import {
    acceptsPath,
    addSources,
    peopleFor,
    unassignedFor,
    type PickedSource,
    type PeopleSourceRow,
    type SourceRule,
  } from "./multi-sources.ts";

  const catalog = useLibraryCatalog();

  let {
    rule,
    library,
    selected,
    disabled,
    error,
    linkedMissing = false,
    linkedNotListed = false,
    change,
    fixedPeople,
  }: {
    rule: SourceRule;
    library?: Library;
    selected: PickedSource[];
    fixedPeople?: PeopleSourceRow[];
    disabled: boolean;
    error?: string;
    linkedMissing?: boolean;
    linkedNotListed?: boolean;
    change: (next: PickedSource[]) => void;
  } = $props();
  const people = $derived(fixedPeople ?? peopleFor(rule, library));
  const unassigned = $derived(unassignedFor(rule, library));
  const owner = $derived(rule.onePerson ? selected.find(({ person }) => person)?.person : undefined);
  const all = $derived(people.flatMap(({ files }) => files.slice(0, 1)));
  const allSelected = $derived(all.every(({ person }) => selected.some((item) => item.person?.id === person?.id)));
  const id = $derived(`tool-field-${rule.field}`);
  const listed = $derived(rule.priorityOrder ? selected : selected.filter(({ person }) => !person));
  let notice = $state("");

  function update(next: PickedSource[]) {
    notice = "";
    change(next);
  }

  function move(index: number, offset: number) {
    const next = [...selected];
    const current = next[index];
    const swapped = next[index + offset];
    if (current === undefined || swapped === undefined) return;
    next[index] = swapped;
    next[index + offset] = current;
    update(next);
  }

  function add(path: string) {
    if (!acceptsPath(rule, path)) {
      notice = message("next.tools.multiSources.choose", { accepts: rule.accepts });
      return;
    }
    const known = [...people.flatMap(({ files }) => files), ...unassigned].find((item) => item.path === path);
    if (
      !known &&
      library?.people.some(({ files }) => files.some((file) => (file.location ?? file.path) === path)) &&
      rule.formats.length
    ) {
      notice = message("next.tools.multiSources.notReady");
      return;
    }
    const next = addSources(rule, selected, [known ?? { path, name: path.split(/[/\\]/).at(-1) || path }]);
    if (next.length === selected.length) {
      notice = selected.some((entry) => entry.path === path)
        ? message("next.tools.multiSources.alreadySelected")
        : message("next.tools.multiSources.useLibraryRow");
    } else update(next);
  }
</script>

<section
  class="sources"
  class:sheet={!fixedPeople}
  class:sheet-pad={!fixedPeople}
  aria-labelledby={`${id}-label`}
  {id}
  tabindex="-1"
>
  <header>
    <h3 id={`${id}-label`}>{rule.title}</h3>
    <div class="bulk">
      {#if !rule.onePerson && all.length}
        <button
          type="button"
          class="ui-button"
          data-size="small"
          data-kind="quiet"
          disabled={disabled || allSelected}
          onclick={() =>
            update(
              addSources(
                rule,
                selected,
                all.filter(({ person }) => !selected.some((entry) => entry.person?.id === person?.id))
              )
            )}
        >
          {message("next.ui.tools.multiSources.select-all")}
        </button>
      {/if}
      <button
        type="button"
        class="ui-button"
        data-size="small"
        data-kind="quiet"
        disabled={disabled || !selected.length}
        onclick={() => update([])}
      >
        {message("next.ui.tools.multiSources.clear")}
      </button>
    </div>
  </header>
  {#if rule.guidance}<p class="hint">{rule.guidance}</p>{/if}
  {#if !library && !fixedPeople}<p class="hint">
      {message("next.ui.tools.multiSources.library-people-are-not-available-yet")}
    </p>{/if}
  {#if people.length}
    <ul class="people" aria-label={message("next.ui.tools.multiSources.library-people")}>
      {#each people as { person, files, reason, reasonIsAbsence, warning } (person.id)}
        {@const picks = selected.filter((entry) => entry.person?.id === person.id)}
        {@const [first] = picks.length ? picks : files}
        {@const blocked = owner && owner.id !== person.id}
        <li>
          <label class="person">
            <input
              type="checkbox"
              checked={Boolean(picks.length)}
              disabled={disabled || !first || Boolean(blocked)}
              aria-label={person.name}
              aria-describedby={`${id}-${person.id}`}
              onchange={() => {
                if (picks.length) update(selected.filter((entry) => entry.person?.id !== person.id));
                else if (first) update(addSources(rule, selected, [first]));
              }}
            />
            <Avatar {person} size={64} class="source-avatar" />
            <span class="person-copy">
              <strong>{person.name}</strong>
              <span class="hint" id={`${id}-${person.id}`}>
                {#if !first}{reasonIsAbsence && (catalog.truncated() || library?.truncated)
                    ? message("next.library.limit.notListed")
                    : reason}
                {:else if blocked}{message("next.ui.tools.multiSources.choose-files-from-one-person-at")}
                {:else}
                  {first.name}{picks.length > 1
                    ? message("next.ui.tools.multiSources.value1-more", { value1: picks.length - 1 })
                    : ""}
                  {first.file?.build ? ` · ${first.file.build}` : ""}
                  {rule.primary && selected[0]?.path === first.path
                    ? message("next.ui.tools.multiSources.main-vcf")
                    : ""}
                  {#if warning}<br />{warning}{/if}
                {/if}
              </span>
            </span>
          </label>
          {#if first?.file && !blocked}<span class="tag">{first.file.tag}</span>{/if}
          {#if picks.length && files.length > 1}
            {#if rule.oneFilePerPerson}
              <select
                class="tool-input change-file"
                aria-label={message("next.ui.tools.multiSources.change-file-for-value1", { value1: person.name })}
                value=""
                {disabled}
                onchange={(event) => {
                  const replacement = files.find((entry) => entry.file?.id === event.currentTarget.value);
                  if (replacement)
                    update(selected.map((entry) => (entry.person?.id === person.id ? replacement : entry)));
                  event.currentTarget.value = "";
                }}
              >
                <option value="" disabled>{message("next.ui.tools.multiSources.change-file")}</option>
                {#each files as entry (entry.path)}
                  <option value={entry.file?.id} disabled={selected.some(({ path }) => path === entry.path)}>
                    {entry.name}
                  </option>
                {/each}
              </select>
            {:else}
              <details class="change-file">
                <summary>
                  {message("next.ui.tools.multiSources.choose-files")}
                  <span class="visually-hidden">{message("next.ui.tools.multiSources.for")} {person.name}</span>
                </summary>
                {#each files as entry (entry.path)}
                  <label>
                    <input
                      type="checkbox"
                      {disabled}
                      checked={picks.some(({ path }) => path === entry.path)}
                      onchange={(event) =>
                        update(
                          event.currentTarget.checked
                            ? addSources(rule, selected, [entry])
                            : selected.filter(({ path }) => path !== entry.path)
                        )}
                    />
                    {entry.name}
                  </label>
                {/each}
              </details>
            {/if}
          {/if}
        </li>
      {/each}
    </ul>
  {:else if library}
    <p class="hint" role="status">
      {message(
        catalog.truncated() || library?.truncated
          ? "next.library.limit.notListed"
          : "next.ui.tools.multiSources.no-people-in-the-library-add"
      )}
    </p>
  {/if}
  {#if unassigned.length}
    <details class="unassigned">
      <summary>{message("next.ui.tools.multiSources.unassigned-library-files")}</summary>
      {#each unassigned as entry (entry.path)}
        <label>
          <input
            type="checkbox"
            {disabled}
            checked={selected.some(({ path }) => path === entry.path)}
            onchange={(event) =>
              update(
                event.currentTarget.checked
                  ? addSources(rule, selected, [entry])
                  : selected.filter(({ path }) => path !== entry.path)
              )}
          />{entry.name}
        </label>
      {/each}
    </details>
  {/if}
  {#if listed.length}
    <ul
      class="extras"
      aria-label={rule.priorityOrder
        ? message("next.ui.tools.multiSources.files-in-priority-order")
        : message("next.ui.tools.multiSources.other-selected-files")}
    >
      {#each listed as entry, index (entry.path)}
        <li>
          <span>
            {rule.priorityOrder ? `${index + 1}. ` : ""}{entry.name}{rule.primary && selected[0]?.path === entry.path
              ? message("next.ui.tools.multiSources.main-vcf")
              : ""}
          </span>
          <div class="bulk">
            {#if rule.priorityOrder}
              <button
                type="button"
                class="ui-button"
                data-size="small"
                data-kind="quiet"
                aria-label={message("next.ui.tools.multiSources.move-value1-earlier", { value1: entry.name })}
                disabled={disabled || index === 0}
                onclick={() => move(index, -1)}
              >
                <ArrowUp size={16} aria-hidden="true" />
              </button>
              <button
                type="button"
                class="ui-button"
                data-size="small"
                data-kind="quiet"
                aria-label={message("next.ui.tools.multiSources.move-value1-later", { value1: entry.name })}
                disabled={disabled || index === listed.length - 1}
                onclick={() => move(index, 1)}
              >
                <ArrowDown size={16} aria-hidden="true" />
              </button>
            {/if}
            <button
              type="button"
              class="ui-button"
              data-size="small"
              data-kind="quiet"
              {disabled}
              aria-label={message("next.ui.tools.multiSources.remove-value1", { value1: entry.name })}
              onclick={() => update(selected.filter(({ path }) => path !== entry.path))}
            >
              {message("next.ui.tools.multiSources.remove")}
            </button>
          </div>
        </li>
      {/each}
    </ul>
  {/if}
  <footer>
    {#if !fixedPeople}
      <PathPicker
        label={rule.folders
          ? message("next.ui.tools.multiSources.file-or-folder")
          : message("next.ui.tools.multiSources.input-file")}
        buttonText={rule.folders
          ? message("next.tools.multiSources.addFileOrFolder")
          : message("next.tools.multiSources.addFile")}
        allowLibrary={false}
        mode={rule.folders ? "file-or-folder" : "file"}
        formats={rule.formats}
        matchesPath={(path: string) => acceptsPath(rule, path)}
        {disabled}
        choose={add}
      />
    {/if}
    <span role="status">
      {selected.length}
      {selected.length === 1 ? message("next.ui.tools.multiSources.file") : message("next.ui.tools.multiSources.files")}
      {message("next.ui.tools.multiSources.selected")}
    </span>
  </footer>
  {#if selected.some(({ file }) => !file)}<p class="hint">
      {message("next.ui.tools.multiSources.links-restore-library-files-only-add")}
    </p>{/if}
  {#if linkedMissing}<p class="hint" role="status">
      {message(
        linkedNotListed
          ? "next.library.limit.linkedNotListed"
          : "next.ui.tools.multiSources.a-linked-file-is-not-available"
      )}
    </p>{/if}
  {#if notice || error}<p class="problem" role="alert">{notice || error}</p>{/if}
</section>

<style>
  header,
  footer,
  .bulk {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px 10px;
  }
  header,
  footer {
    justify-content: space-between;
  }
  .sources {
    margin-block-start: 14px;
  }
  footer {
    margin-block-start: 10px;
  }
  .bulk {
    gap: 4px;
  }
  h3,
  p {
    margin: 0;
  }
  p.hint {
    margin-block: 4px 8px;
  }
  footer span,
  .hint {
    color: var(--c-text-3);
    font-size: 13px;
    overflow-wrap: anywhere;
  }
  ul {
    list-style: none;
    margin: 8px 0 0;
    padding: 0;
  }
  li {
    border-block-start: 1px solid var(--c-border);
    padding: 8px 0;
  }
  .people li {
    display: grid;
    grid-template-columns: minmax(0, 1fr) max-content;
    align-items: center;
    gap: 4px 10px;
  }
  .people li:has(select) {
    grid-template-columns: minmax(0, 1fr) max-content minmax(0, 8.5rem);
  }
  .people details.change-file {
    grid-column: 1 / -1;
    margin-inline-start: 24px;
  }
  .person,
  details label {
    display: flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
  }
  .person :global(.source-avatar) {
    width: 22px;
    height: 22px;
    font-weight: 650;
  }
  .person > .person-copy {
    display: grid;
    min-width: 0;
  }
  input {
    margin-inline: 0;
    accent-color: var(--c-primary);
  }
  .tag {
    justify-self: end;
  }
  summary {
    cursor: pointer;
    color: var(--c-text-2);
  }
  details label {
    margin-block: 4px;
    overflow-wrap: anywhere;
  }
  .extras li {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    overflow-wrap: anywhere;
  }
  .extras span {
    min-width: 0;
  }
  .problem {
    color: var(--c-danger);
    margin-block-start: 6px;
  }
  @media (max-width: 560px) {
    .people li:has(select) {
      grid-template-columns: minmax(0, 1fr) max-content;
    }
    .people select.change-file {
      grid-column: 1 / -1;
      justify-self: start;
      margin-inline-start: 24px;
      width: 8.5rem;
    }
  }
</style>
