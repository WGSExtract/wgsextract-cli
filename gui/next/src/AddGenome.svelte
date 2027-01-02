<script lang="ts">
  import StateNotice from "./components/StateNotice.svelte";
  import SexValue from "./components/SexValue.svelte";
  import { formatList, message, plural } from "./locale.ts";
  import { onMount, tick, untrack } from "svelte";
  import { Plus, Upload } from "@lucide/svelte";
  import AddFilePicker from "./AddFilePicker.svelte";
  import AddIndex from "./AddIndex.svelte";
  import FolderScanImport from "./FolderScanImport.svelte";
  import Status from "./components/Status.svelte";
  import LibraryDialog from "./LibraryDialog.svelte";
  import { LibraryError, register, sameBrowseFile, type BrowseEntry, type Registration } from "./library-edit.ts";
  import { ownershipProblem, staleLibraryMessage } from "./library-limit.ts";
  import PersonSuggestions from "./PersonSuggestions.svelte";
  import { bytes } from "./jobs/format.ts";
  import type { GenomeFile, LibraryReadResult, Person } from "./library.ts";
  import {
    buildReference,
    fileDepth,
    fileIssue,
    fileKind,
    personHref,
    referenceIssue,
    relativeFolder,
  } from "./routes/library/model.ts";
  import { confirmedNumericMate, hasNumericCompetitor } from "./routes/library/intake-pairs.ts";
  import { parentPath, readGroups, type ReadGroup } from "./routes/library/read-pairs.ts";
  import { text } from "./strings.ts";

  let {
    people,
    initialPerson,
    initialFiles,
    inventory,
    assignment = false,
    version,
    installed,
    refresh,
  }: {
    people: Person[];
    initialPerson?: string;
    version: string;
    installed: boolean;
    initialFiles: BrowseEntry[];
    inventory: GenomeFile[];
    assignment?: boolean;
    refresh: () => Promise<LibraryReadResult | undefined>;
  } = $props();
  type Choice = {
    file: BrowseEntry;
    personId: string;
    name: string;
    folder: string;
    receipt?: Registration;
    uncertain?: boolean;
    reselect?: boolean;
    error?: string;
  };
  type NumericPair = { first: Choice; second: Choice };
  const skip = "skip";
  const limit = 20;
  const scope = new AbortController();
  // Keep the receipt on screen after refreshing a successfully assigned file.
  const startingFiles = untrack(() => initialFiles);
  const staleAssignment = untrack(() => assignment && !startingFiles.length);
  const key = ({ root, path }: BrowseEntry) => `${root}/${path}`;
  let trail: BrowseEntry[] = $state([]);
  let choices: Choice[] = $state([]);
  let heldPairs = $state.raw<NumericPair[]>([]);
  let editingName = $state<Choice>();
  let picking = $state(false);
  let scanningFolder = $state(false);
  let creatingPerson = $state(false);
  let createdPerson = $state<{ id: string; name: string }>();
  let dragOver = $state(false);
  let dropHelp = $state(false);
  let droppedReports = $state<string[]>([]);
  let pickerMode = $state<"files" | "folder">("files");
  let pickerHeading = $state<HTMLElement>();
  let saving = $state(false);
  let refreshing = $state(false);
  let requiresReview = $state("");
  let refreshFailed = $state(false);
  let reviewHeading = $state<HTMLElement>();
  let nextAction = $state<HTMLAnchorElement>();
  let selectionVersion = "";
  let omittedAddedFiles = $state<Set<string>>(new Set());
  // Keep a failed pair together even if later selections change filename groups.
  const active = $derived(
    choices.filter((choice) => !heldPairs.some(({ first, second }) => choice === first || choice === second))
  );
  const unsaved = $derived(active.filter((choice) => !choice.receipt && !choice.uncertain));
  const wanted = $derived(unsaved.filter(({ personId }) => personId !== skip));
  const added = $derived(choices.filter((choice) => choice.receipt));
  const intakeBusy = $derived(saving || refreshing);
  const canSave = $derived(
    !intakeBusy &&
      !requiresReview &&
      wanted.length > 0 &&
      wanted.every(
        ({ personId, name, reselect }) =>
          !reselect && (personId ? people.some(({ id }) => id === personId) : Boolean(name.trim()))
      )
  );
  const returnTo = $derived(initialPerson ? personHref(initialPerson) : "/next/");
  const known = $derived(
    new Map(inventory.flatMap((file) => (file.selection?.file_version ? [[file.selection.file_version, file]] : [])))
  );

  function canGroupNumericPair(a: Choice, b: Choice) {
    if (a.personId || b.personId) {
      if (a.personId === skip || a.personId !== b.personId) return false;
      const owner = people.find(({ id }) => id === a.personId);
      return owner && !hasNumericCompetitor(owner.files, a.file, b.file);
    }
    // A matching prefix must not remove the input while someone is typing.
    if (editingName === a || editingName === b) return false;
    return Boolean(a.name.trim()) && a.name.trim() === b.name.trim();
  }

  const groups = $derived(
    readGroups(
      active.map((choice) => ({ choice, name: choice.file.name })),
      ({ choice }) =>
        choice.file.kind === "FASTQ" ? JSON.stringify([choice.file.root, parentPath(choice.file.path)]) : undefined
    )
      .flatMap<ReadGroup<{ choice: Choice; name: string }>>((group) => {
        const [first, second] = group.files;
        if (!group.numericRepeat || !second || canGroupNumericPair(first.choice, second.choice)) return [group];
        return group.files.map((file) => ({ name: file.name, files: [file] }));
      })
      .sort((a, b) => Number(a.files[0].choice.file.kind === "FASTQ") - Number(b.files[0].choice.file.kind === "FASTQ"))
  );
  const pendingItems = $derived(
    groups.filter(({ files }) => files.some(({ choice }) => wanted.includes(choice))).length
  );
  const skippedItems = $derived(
    groups.filter(({ files }) => files.every(({ choice }) => choice.personId === skip)).length
  );
  const completeItems = $derived(groups.filter(({ files }) => files.every(({ choice }) => choice.receipt)).length);
  const savedPeople = $derived([...new Set(added.flatMap(({ receipt }) => (receipt ? [receipt.person_id] : [])))]);
  const savedPersonId = $derived(
    !wanted.length && !heldPairs.length && !requiresReview && !refreshFailed && savedPeople.length === 1
      ? savedPeople[0]
      : undefined
  );
  const savedPerson = $derived(people.find(({ id }) => id === savedPersonId));
  const found = $derived(text.foundFiles(groups.length + heldPairs.length + droppedReports.length));
  const addLabel = $derived(
    pendingItems === wanted.length
      ? text.addCount(wanted.length)
      : plural({ one: "next.intake.addItems.one", other: "next.intake.addItems.other" }, pendingItems)
  );
  const destinations = $derived([
    ...new Set(
      wanted
        .map(({ personId }) => people.find(({ id }) => id === personId)?.name)
        .filter((name): name is string => !!name)
    ),
  ]);
  const newPeople = $derived(new Set(wanted.filter(({ personId }) => !personId).map(({ name }) => name.trim())).size);
  const targetSummary = $derived(
    formatList(newPeople ? [...destinations, text.newPeopleCount(newPeople)] : destinations, { type: "conjunction" })
  );
  const fixes = $derived(
    wanted.flatMap(({ file, personId }) => {
      const saved = known.get(file.file_version ?? "");
      if (!saved || !fileIssue(saved)) return [];
      const owner = people.find(({ id }) => id === personId);
      return [owner ? text.personRepairFile(owner.name, saved.tag) : saved.name];
    })
  );

  onMount(() => {
    for (const file of startingFiles) choose(file, false);
    if (startingFiles.length) void review();
    return () => scope.abort();
  });

  async function pick(mode: "files" | "folder") {
    if (intakeBusy) return;
    scanningFolder = false;
    pickerMode = mode;
    picking = true;
    await tick();
    pickerHeading?.focus();
  }

  function openFolderScan() {
    if (intakeBusy) return;
    picking = false;
    scanningFolder = true;
  }

  function drag(event: DragEvent) {
    if (intakeBusy || !event.dataTransfer?.types.includes("Files")) return;
    event.preventDefault();
    dragOver = event.type === "dragover";
    if (event.type === "drop") {
      dropHelp = true;
      droppedReports = [
        ...new Set(
          Array.from(event.dataTransfer.files)
            .slice(0, limit)
            .filter(({ name }) => /\.pdf$/i.test(name))
            .map(({ name }) => name)
        ),
      ];
      void pick("files");
    }
  }

  function choose(file: BrowseEntry, toggle = true) {
    const existing = choices.find((choice) => sameBrowseFile(choice.file, file));
    if (existing) {
      if (toggle && unsaved.includes(existing)) choices = choices.filter((choice) => choice !== existing);
    } else if (file.file_version && choices.length < limit) {
      selectionVersion ||= version;
      const peer = readGroups(
        [...active, { file }].map((candidate) => ({ name: candidate.file.name, candidate })),
        ({ candidate }) =>
          candidate.file.kind === "FASTQ"
            ? JSON.stringify([candidate.file.root, parentPath(candidate.file.path)])
            : undefined
      )
        .find(
          ({ files, numericRepeat }) =>
            !numericRepeat && files.length === 2 && files.some(({ candidate }) => candidate.file === file)
        )
        ?.files.find(({ candidate }) => candidate.file !== file)?.candidate;
      const selectedPeer = peer && "personId" in peer ? peer : undefined;
      const path = relativeFolder(parentPath(file.path));
      const root = trail[0]?.root === file.root ? relativeFolder(trail[0].name) : undefined;
      const folder = [root, path].filter(Boolean).join("/") || known.get(file.file_version ?? "")?.folder || "";
      choices.push({
        file,
        folder,
        personId: selectedPeer?.receipt?.person_id ?? selectedPeer?.personId ?? initialPerson ?? "",
        name: selectedPeer?.name ?? "",
      });
    }
  }

  function choosePairAgain(pair: NumericPair) {
    choices = choices.filter((choice) => choice !== pair.first && choice !== pair.second);
    heldPairs = heldPairs.filter((held) => held !== pair);
    void pick("files");
  }

  async function review() {
    picking = false;
    await tick();
    reviewHeading?.focus();
  }

  async function reload() {
    refreshing = true;
    refreshFailed = false;
    try {
      const inventory = await refresh();
      if (!inventory?.version) refreshFailed = true;
      if (inventory) {
        const listed = new Set(
          [...inventory.people.flatMap(({ files }) => files), ...inventory.unassigned].map(({ id }) => id)
        );
        omittedAddedFiles = new Set(
          inventory.truncated
            ? added.flatMap(({ receipt }) => (receipt && !listed.has(receipt.file_id) ? [receipt.file_id] : []))
            : []
        );
      }
      return inventory;
    } finally {
      refreshing = false;
    }
  }

  async function refreshReview() {
    const fresh = await reload();
    if (!fresh?.version || scope.signal.aborted) return;
    selectionVersion = fresh.version;
    heldPairs = heldPairs.filter(({ second }) => {
      const id = confirmedNumericMate(fresh, second.personId, second.file);
      if (!id) return true;
      second.receipt = { person_id: second.personId, file_id: id };
      second.uncertain = false;
      return false;
    });
    requiresReview = "";
    for (const choice of unsaved) {
      if (choice.personId && choice.personId !== skip && !people.some(({ id }) => id === choice.personId)) {
        choice.personId = "";
        choice.name = "";
      }
    }
    await tick();
    reviewHeading?.focus();
  }

  function failed(choice: Choice, reason: unknown) {
    const code = reason instanceof LibraryError ? reason.code : undefined;
    const problem = staleLibraryMessage(reason);
    if (problem) {
      if (code !== "library_changed") choice.uncertain = true;
      requiresReview = problem;
    } else if (reason instanceof LibraryError && code === "library_truncated") {
      choice.error = ownershipProblem(reason);
    } else if (reason instanceof LibraryError && reason.status < 500) {
      choice.reselect = code === "file_changed" || code === "path_not_allowed";
      choice.error =
        code === "file_changed"
          ? text.addFileChanged
          : code === "path_not_allowed"
            ? text.addOutsideScope
            : code === "file_unlisted"
              ? text.addUnlisted
              : code === "library_read_only"
                ? text.addReadOnly
                : text.addFailed;
    } else {
      choice.uncertain = true;
      requiresReview = text.addReviewRequired;
    }
  }

  function assign(members: Choice[], personId: string) {
    for (const member of members) member.personId = personId;
  }

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (!canSave) return;
    editingName = undefined;
    const batch = [...wanted];
    const numericPairs: NumericPair[] = [];
    // Registering R1 alone saves a single-end default that numeric inference
    // must respect. Swap only these two pending requests, not unrelated files.
    for (const { files, numericRepeat } of groups) {
      if (!numericRepeat || files.length !== 2) continue;
      const [first, second] = files;
      const one = batch.indexOf(first.choice);
      const two = batch.indexOf(second.choice);
      if (one < 0 || two < 0) continue;
      numericPairs.push({ first: first.choice, second: second.choice });
      if (one < two) {
        batch[one] = second.choice;
        batch[two] = first.choice;
      }
    }
    saving = true;
    try {
      for (const [index, choice] of batch.entries()) {
        choice.error = undefined;
        const name = choice.name.trim();
        const newPerson = !choice.personId;
        const destination = choice.personId ? { person_id: choice.personId } : { name };
        try {
          const receipt = await register(choice.file, destination, selectionVersion, scope.signal);
          if (scope.signal.aborted) return;
          choice.receipt = receipt;
          choice.personId = receipt.person_id;
          if (newPerson) {
            for (const other of unsaved) {
              if (!other.personId && other.name.trim() === name) other.personId = receipt.person_id;
            }
          }
          if (receipt.refresh_required) {
            requiresReview = text.librarySavedRefreshRequired;
            break;
          }
          if (receipt.version) selectionVersion = receipt.version;
          else if (index + 1 < batch.length) {
            requiresReview = text.addReviewRequired;
            break;
          }
        } catch (reason) {
          if (scope.signal.aborted) return;
          failed(choice, reason);
          const pair = numericPairs.find(({ second }) => second === choice);
          if (pair && choice.uncertain) heldPairs = [...heldPairs, pair];
          break;
        }
      }
      if (!scope.signal.aborted && added.length) await reload();
    } finally {
      saving = false;
      if (!scope.signal.aborted) {
        await tick();
        if (nextAction) nextAction.focus();
        else reviewHeading?.focus();
      }
    }
  }
</script>

{#if staleAssignment}
  <div class="heading"><div><h1>{text.choosePerson}</h1></div></div>
  <StateNotice kind="info" title={text.addFileChanged} announce="status" />
{:else}
  <div class="heading">
    <div>
      <h1>{text.add}</h1>
      <p>{text.addHelp}</p>
    </div>
  </div>
  <section
    class="sheet drop-zone"
    class:dragOver
    aria-label={text.dropFiles}
    ondragover={drag}
    ondragleave={drag}
    ondrop={drag}
  >
    <Upload size={18} aria-hidden="true" />
    <div>
      <strong>{text.dropFiles}</strong>
      <p>{text.dropHelp}</p>
    </div>
    <div class="drop-actions">
      <button
        class="ui-button"
        data-kind="primary"
        data-size="small"
        type="button"
        disabled={intakeBusy}
        onclick={openFolderScan}
      >
        {message("next.scan.scanFolderAction")}
      </button>
      {#if picking || !unsaved.length || pickerMode !== "files"}
        <button class="ui-button" data-size="small" type="button" disabled={intakeBusy} onclick={() => pick("files")}>
          {text.browseForFiles}
        </button>
      {/if}
      {#if picking || !unsaved.length || pickerMode !== "folder"}
        <button class="ui-button" data-size="small" type="button" disabled={intakeBusy} onclick={() => pick("folder")}>
          {text.browseForFolder}
        </button>
      {/if}
      <button
        class="ui-button"
        data-size="small"
        type="button"
        disabled={intakeBusy}
        onclick={() => {
          creatingPerson = true;
        }}
      >
        {message("next.library.personCreate.withoutFiles")}
      </button>
    </div>
    <details class="file-help">
      <summary>{text.whichFiles}</summary>
      <p>{text.supportedFiles}</p>
    </details>
  </section>
  {#if dropHelp}<p role="status">{text.droppedHelp}</p>{/if}
  {#if droppedReports.length && !choices.length}
    <ul class="sheet sheet-rows ignored-reports">
      {#each droppedReports as name (name)}<li class="sheet-pad">
          <span class="filename">{name}</span> · {text.skipReport}
        </li>{/each}
    </ul>
  {/if}
  {#if createdPerson}
    <p class="add-receipt" role="status">
      {message("next.library.personCreate.createdNamed", { name: createdPerson.name })}
      <a class="ui-button" data-size="small" href={personHref(createdPerson)}>
        {text.openNamedPerson(createdPerson.name)}
      </a>
    </p>
  {/if}
  {#if creatingPerson}
    <LibraryDialog
      action={{ kind: "new_person" }}
      {version}
      cancel={() => {
        creatingPerson = false;
      }}
      reload={() => {
        creatingPerson = false;
        void reload();
      }}
      saved={(_msg: string, options?: { person?: { id: string; name: string } }) => {
        creatingPerson = false;
        createdPerson = options?.person;
        void reload();
      }}
    />
  {/if}
  {#if scanningFolder}
    <FolderScanImport {people} {initialPerson} {version} signal={scope.signal} {refresh} />
  {/if}
  {#if picking}
    <AddFilePicker
      signal={scope.signal}
      {trail}
      selected={choices.map(({ file }) => file)}
      {limit}
      bind:heading={pickerHeading}
      folderMode={pickerMode === "folder"}
      locked={saving || refreshing}
      navigate={(next: BrowseEntry[]) => {
        trail = next;
      }}
      choose={(entry: BrowseEntry) => choose(entry)}
      chooseAll={(entries: BrowseEntry[]) => {
        for (const entry of entries) choose(entry, false);
      }}
      {review}
    />
  {/if}
  {#if choices.length}
    <form class="review-form" onsubmit={save} aria-labelledby="review-genomes">
      <section class="review-section" aria-label={text.reviewFiles}>
        <div class="review-heading">
          <h2 id="review-genomes" tabindex="-1" bind:this={reviewHeading}>{found}</h2>
          {#if !picking && unsaved.length}
            <button
              class="ui-button"
              data-size="small"
              data-kind="quiet"
              type="button"
              disabled={intakeBusy}
              onclick={() => pick(pickerMode)}
            >
              {text.changeSelection}
            </button>
          {/if}
        </div>
        <ol class="sheet sheet-rows review-list">
          {#each heldPairs as pair (key(pair.second.file))}
            <li>
              <p role="alert" class="library-edit-error">
                {message("next.intake.uncertainPair", { first: pair.first.file.name, second: pair.second.file.name })}
              </p>
              <button
                class="ui-button"
                type="button"
                disabled={intakeBusy || Boolean(requiresReview)}
                onclick={() => choosePairAgain(pair)}
              >
                {message("next.intake.choosePairAgain")}
              </button>
            </li>
          {/each}
          {#each groups as group (key(group.files[0].choice.file))}
            {@const lead = group.files[0].choice}
            {@const members = group.files.map(({ choice }) => choice)}
            {@const receipts = members.filter(({ receipt }) => receipt)}
            {@const firstReceipt = receipts[0]}
            {@const receipt = firstReceipt?.receipt}
            {@const owner = receipt && people.find(({ id }) => id === receipt.person_id)}
            {@const editable = members.filter(({ receipt, uncertain }) => !receipt && !uncertain)}
            {@const choice = editable[0]}
            {@const metadata = members.map(({ file }) => known.get(file.file_version ?? ""))}
            {@const file = metadata[0]}
            {@const folder = relativeFolder(lead.folder)}
            <li>
              <div class="file-line">
                <span class="tag">{lead.file.kind === "RAW" ? "MICROARRAY" : lead.file.kind}</span>
                <strong class="filename">{group.name}</strong>
                <span class="file-path">
                  {[
                    folder,
                    metadata.every((item) => item !== undefined)
                      ? bytes(metadata.reduce((size, item) => size + (item?.size_gb ?? 0), 0) * 1e9)
                      : "",
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </span>
              </div>
              <dl class="file-facts">
                <div>
                  <dt>{text.kind}</dt>
                  <dd>{file?.kit ?? fileKind(lead.file.kind)}</dd>
                </div>
                <div>
                  <dt>{text.build} · {text.referenceTerm}</dt>
                  <dd>
                    {lead.file.kind === "FASTQ"
                      ? text.notAligned
                      : (file && buildReference(file)) || text.referenceUnknown}
                  </dd>
                </div>
                <div>
                  <dt>{text.reads}</dt>
                  <dd>
                    {members.length === 2
                      ? text.pairDetected
                      : lead.file.kind === "FASTQ"
                        ? text.noMateSelected
                        : lead.file.kind === "BAM" || lead.file.kind === "CRAM"
                          ? text.notChecked
                          : text.notApplicable}
                  </dd>
                </div>
                <div>
                  <dt>{text.depth}</dt>
                  <dd>{fileDepth(file) ?? text.notMeasured}</dd>
                </div>
                <div>
                  <dt>{text.sex}</dt>
                  <dd><SexValue value={file?.sex} label={file?.sex ?? text.notChecked} /></dd>
                </div>
              </dl>
              {#if members.length === 2}<p class="file-path">{text.pairedReads}</p>{/if}
              {#if receipt && firstReceipt}
                <p class="add-receipt">
                  {receipts.length === members.length
                    ? text.addSaved
                    : message("next.intake.partialPair", { file: firstReceipt.file.name })}
                  {#if savedPersonId !== receipt.person_id}
                    <a class="ui-button" data-size="small" href={personHref(owner ?? receipt.person_id)}>
                      {owner ? text.openNamedPerson(owner.name) : text.openPerson}
                    </a>
                  {/if}
                </p>
              {/if}
              {#each members as member (key(member.file))}
                {#if member.receipt}
                  {@const file = owner?.files.find(({ id }) => id === member.receipt?.file_id)}
                  {#if installed && file}<AddIndex {file} person={owner} />{/if}
                  {#if omittedAddedFiles.has(member.receipt.file_id)}<p role="status">
                      {message("next.library.limit.added")}
                    </p>{/if}
                {:else if member.uncertain}
                  <p role="alert" class="library-edit-error">{text.addUncertain}</p>
                {/if}
                {#if member.error && member.personId !== skip}<p role="alert" class="library-edit-error">
                    {member.error}
                  </p>{/if}
              {/each}
              {#if choice}
                <div class="assign">
                  <label>
                    {text.whoseFile}
                    <select
                      value={choice.personId}
                      disabled={intakeBusy || Boolean(receipt)}
                      onchange={(event) => assign(editable, event.currentTarget.value)}
                    >
                      <option value="">{text.newPerson}</option>
                      {#each people as person (person.id)}<option value={person.id}>{person.name}</option>{/each}
                      <option value={skip}>{text.skipFile}</option>
                    </select>
                  </label>
                  {#if !choice.personId}
                    <label>
                      {text.personName}<input
                        value={choice.name}
                        maxlength="120"
                        required
                        disabled={intakeBusy}
                        oninput={(event) => {
                          if (members.length === 1) editingName = choice;
                          for (const member of editable) member.name = event.currentTarget.value;
                        }}
                        onblur={() => {
                          editingName = undefined;
                        }}
                      />
                    </label>
                  {/if}
                </div>
                {#if choice.personId !== skip}
                  {#if file && fileIssue(file)}
                    <p><Status tone="needs_fix">{fileIssue(file)}</Status></p>
                    {#if file.readiness?.index === "missing"}<p class="file-path">{text.indexHelp}</p>{/if}
                  {:else if file && referenceIssue(file) && file.ref}
                    <p class="file-path">{text.referenceNeeded(file.ref)} {text.referenceAvailability}</p>
                  {/if}
                  {#if choice.file.kind === "VCF" || choice.file.kind === "gVCF"}
                    <PersonSuggestions
                      file={choice.file}
                      {people}
                      saving={intakeBusy}
                      choosePerson={(id: string) => {
                        choice.personId = id;
                      }}
                    />
                  {/if}
                {/if}
              {/if}
            </li>
          {/each}
          {#each droppedReports as name (name)}
            <li class="ignored-report"><span class="filename">{name}</span> · {text.skipReport}</li>
          {/each}
        </ol>
        {#if unsaved.filter(({ personId }) => !personId).length > 1}<p class="file-path">{text.addSameName}</p>{/if}
        {#if requiresReview}<p role="alert" class="library-edit-error">{requiresReview}</p>{/if}
        {#if refreshFailed}<p role="alert" class="library-edit-error">{text.addRefreshFailed}</p>{/if}
      </section>
      <div class="sticky-actions review-footer">
        <div class="confirmation-summary" role="status">
          {#if wanted.length}<strong>
              {pendingItems === wanted.length
                ? targetSummary
                  ? text.addForPeople(wanted.length, targetSummary)
                  : addLabel
                : targetSummary
                  ? message("next.intake.addItemsFor", { items: addLabel, people: targetSummary })
                  : addLabel}
            </strong>{/if}
          {#if fixes.length}<span> · {text.thenReviewFixes(fixes)}</span>{/if}
          {#if groups.some(({ files }) => files.length > 1)}
            <small>
              {message("next.intake.itemSummary", {
                added: completeItems,
                files: wanted.length,
                skipped: skippedItems + droppedReports.length,
              })}
            </small>
          {:else if added.length || skippedItems || droppedReports.length}
            <small>{text.addSummary(added.length, wanted.length, skippedItems + droppedReports.length)}</small>
          {/if}
        </div>
        <div class="review-actions">
          {#if requiresReview || refreshFailed || heldPairs.length}
            <button class="ui-button" type="button" disabled={intakeBusy} onclick={refreshReview}>
              {text.refreshLibrary}
            </button>
          {/if}
          {#if wanted.length}
            <a class="ui-button" data-kind="quiet" href={returnTo}>{text.cancel}</a>
            <button class="ui-button" data-kind="primary" type="submit" disabled={!canSave}>
              <Plus size={16} aria-hidden="true" />{saving ? text.adding : addLabel}
            </button>
          {:else if savedPersonId}
            <a class="ui-button" data-kind="quiet" href={returnTo}>{text.done}</a>
            <a
              class="ui-button"
              data-kind="primary"
              bind:this={nextAction}
              href={personHref(savedPerson ?? savedPersonId)}
            >
              {savedPerson ? text.openNamedPerson(savedPerson.name) : text.openPerson}
            </a>
          {:else}
            <a class="ui-button" href={returnTo}>{text.done}</a>
          {/if}
        </div>
      </div>
    </form>
  {/if}
{/if}

<style>
  h2 {
    margin: 0;
  }
  .drop-zone {
    border-style: dashed;
    padding: 18px 20px;
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 12px 16px;
  }
  .drop-zone > div:first-of-type {
    flex: 1 1 30ch;
  }
  .drop-zone p {
    margin: 1px 0 0;
    font-size: 13px;
  }
  .drop-zone.dragOver {
    background: var(--c-surface-2);
    border-color: var(--c-primary);
  }
  .drop-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .file-help {
    flex: 1 0 100%;
    border-top: 1px solid var(--c-border);
    padding-block-start: var(--sp-2);
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .file-help summary {
    cursor: pointer;
  }
  :global(.page:has(.drop-zone)) {
    display: flex;
    flex-direction: column;
  }
  .review-form {
    display: flex;
    flex: 1 0 auto;
    flex-direction: column;
  }
  .review-form .sticky-actions {
    margin-block-start: auto;
  }
  .ignored-reports,
  .ignored-report {
    list-style: none;
    padding: 0;
    margin: 0;
    overflow-wrap: anywhere;
  }
  .review-section {
    margin-block: var(--section-gap);
  }
  .review-heading,
  .review-footer,
  .file-line,
  .assign {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.5rem 1rem;
  }
  .add-receipt,
  .ignored-report {
    color: var(--c-text-2);
    font-size: 13px;
  }
  .review-heading,
  .review-footer {
    justify-content: space-between;
  }
  .confirmation-summary {
    flex: 1 1 min(100%, 22rem);
    overflow-wrap: anywhere;
    min-width: 0;
  }
  .confirmation-summary small {
    display: block;
    color: var(--c-text-2);
  }
  .review-actions {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: 0.5rem;
    margin-inline-start: auto;
  }
  .review-list {
    list-style: none;
    padding: 0;
    margin: var(--section-heading-gap) 0 0;
  }
  .review-list li {
    padding: 0.85rem 1rem;
    overflow-wrap: anywhere;
  }
  .review-list p {
    margin-block: 0.4rem;
  }
  .file-path {
    color: var(--c-text-2);
    font-size: 0.875rem;
    overflow-wrap: anywhere;
  }
  .file-line .file-path {
    margin-inline-start: auto;
  }
  .assign {
    align-items: end;
    margin-block: 0.6rem;
  }
  label {
    display: grid;
    gap: 0.25rem;
    max-inline-size: 100%;
  }
  select,
  input {
    inline-size: min(100%, 16rem);
    min-block-size: var(--v2-h);
  }
  input {
    padding: 4px 8px;
    background: var(--c-surface);
    color: var(--c-text);
    border: 1px solid var(--c-border-strong);
    border-radius: var(--r-sm);
    font: inherit;
  }
</style>
