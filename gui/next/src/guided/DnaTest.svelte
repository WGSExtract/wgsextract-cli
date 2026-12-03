<script lang="ts">
  import { untrack } from "svelte";
  import type { Person } from "../library.ts";
  import { text } from "../strings.ts";
  import SourceField from "./SourceField.svelte";
  import { acceptsDna, chips, destinations, dnaRequest, isVcf, type Chip, type DnaOptions, type DnaSubmission } from "./dna-test.ts";
  import { jobLink, localPath, offersOperation, RequestError, startOperation } from "./operations.ts";
  import "./guided.css";

  let { person, submissions }: { person?: Person; submissions: Map<string, DnaSubmission> } = $props();
  let input = $state("");
  let selected = $state<DnaOptions["selected"]>(["all", "myheritage"]);
  let chip = $state<Chip>("myheritage_v2");
  let strand = $state<DnaOptions["strand"]>("");
  let quality = $state<number | null | undefined>();
  let depth = $state<number | null | undefined>();
  let reasons = $state(false);
  let sample = $state("");
  let reference = $state("");
  let available = $state<"checking" | "ready" | "missing" | "error">("checking");
  let checking = $state(0);
  const title = $derived(person ? `DNA-test files for ${person.name}` : "DNA-test files");
  const selectableFiles = $derived(person?.files.filter((file) =>
    file.status === "ready" && file.path && localPath(file.path) && acceptsDna(file.path)) ?? []);
  const params = $derived(person && !selectableFiles.some((file) => file.path === input) ? undefined
    : dnaRequest({ input, selected, chip, strand, quality, depth, reasons, sample, reference }));
  const submission = $derived(submissions.get(input.trim()));
  const locked = $derived(submission !== undefined && submission.state !== "rejected");

  function setInput(path: string) {
    if (path === input) return;
    input = path;
    sample = "";
    reference = "";
  }

  $effect(() => {
    const files = selectableFiles;
    untrack(() => {
      if (person && !files.some((file) => file.path === input)) setInput(files[0]?.path ?? "");
    });
  });

  $effect(() => {
    if (checking >= 0) {
      const controller = new AbortController();
      available = "checking";
      void offersOperation("microarray", controller.signal).then((offered) => {
        if (!controller.signal.aborted) available = offered ? "ready" : "missing";
      }).catch(() => {
        if (!controller.signal.aborted) available = "error";
      });
      return () => controller.abort();
    }
  });

  async function run(event: SubmitEvent) {
    event.preventDefault();
    if (available !== "ready" || !params || locked) return;
    const source = input.trim();
    submissions.set(source, { state: "pending" });
    try {
      const id = await startOperation("microarray", params);
      submissions.set(source, { state: "submitted", id });
    } catch (cause) {
      submissions.set(source, !(cause instanceof RequestError) || cause.status >= 500
        ? { state: "uncertain" }
        : { state: "rejected", pathNotAllowed: cause.code === "path_not_allowed" });
    }
  }
</script>

<article class="guided">
  <header>
    {#if person}<a class="back" href={`#person/${encodeURIComponent(person.id)}`}>{person.name}</a>{/if}
    <h1>{title}</h1>
    <p>Make raw-data files in DNA-test formats. WGS Extract saves them locally; check each service’s rules before sharing.</p>
  </header>

  <details class="guided-more">
    <summary>What are DNA-test files for?</summary>
    <p>Testing companies such as 23andMe, AncestryDNA and MyHeritage use chips to read selected markers rather than your whole genome. Matching sites compare these files to find relatives who share stretches of DNA with you.</p>
    <p>WGS Extract builds marker tables from usable genotypes and leaves unread or uncertain positions blank. Making a file here does not guarantee a service will accept it or find relatives.</p>
    <p>Uploading shares the person’s genotypes with that company: read its privacy terms first.</p>
  </details>

  <form onsubmit={run}>
    <fieldset disabled={locked}>
      <legend>Which formats do you need?</legend>
      <div class="sheet guided-choices">
        {#each destinations as item (item.key)}
          {#if item.key === "23andme_v5"}<div class="guided-divider">Other file formats</div>{/if}
          <label class="guided-choice">
            <input type="checkbox" bind:group={selected} value={item.key}>
            <strong>{item.name}</strong><span>1 file</span><small>{item.description}</small>
          </label>
        {/each}
      </div>
      <p class="guided-note">Each format has its own marker list. This export does not validate whether a service will accept the file.</p>
    </fieldset>

    <fieldset>
      <legend>Source file</legend>
      <SourceField {person} bind:input={() => input, setInput} accepts={acceptsDna} assignedOnly={Boolean(person)}
        hint="Absolute path to a BAM, CRAM or VCF" />
      {#if person}
        {#if !selectableFiles.length}<p>No ready genome file is assigned to this person.</p>{/if}
        <a href="#dna-test">{text.useDifferentFile}</a>
      {/if}
    </fieldset>

    <details class="guided-more">
      <summary>More options</summary>
      <fieldset class="guided-fields" disabled={locked}>
        <legend class="guided-visually-hidden">Export options</legend>
        <label>Chip version <select bind:value={chip} disabled={!selected.includes("myheritage")}>
          {#each chips as item (item.value)}<option value={item.value}>{item.name}</option>{/each}
        </select></label>
        <label>A/T and C/G markers <select bind:value={strand}>
          <option value="">Use server default</option><option value="keep">Keep</option><option value="no-call">Leave blank</option>
        </select></label>
        <label>Minimum genotype quality <input type="number" min="0" placeholder="Default" bind:value={quality}></label>
        <label>Minimum depth <input type="number" min="0" placeholder="Default" bind:value={depth}></label>
        <label>Explain blanks <input type="checkbox" bind:checked={reasons}></label>
        <label>Reference FASTA <input type="text" bind:value={reference} placeholder="Automatic unless specified" spellcheck="false"></label>
        {#if isVcf(input)}
          <label>VCF sample <input type="text" bind:value={sample} placeholder="Required for multi-sample files"></label>
        {/if}
      </fieldset>
    </details>

    <section class="guided-output" aria-labelledby="dna-output">
      <h2 id="dna-output">Output preview</h2>
      {#if selected.length}
        <ul>{#each destinations.filter((item) => selected.includes(item.key)) as item (item.key)}
          <li>{item.key === "myheritage" ? chips.find((value) => value.value === chip)?.name : item.name}</li>
        {/each}</ul>
        {#if !selected.includes("all")}<p>The export also saves a CombinedKit v5 file.</p>{/if}
        {#if reasons}<p>Also writes a table explaining blank calls.</p>{/if}
        <p>Uses the server’s default output location. Jobs shows the exact files and any diagnostics.</p>
      {:else}
        <p>Choose at least one format to preview the files.</p>
      {/if}
    </section>
    {#if available === "checking"}<p role="status">Checking export availability…</p>
    {:else if available === "missing"}<p role="status">DNA-test export isn’t available on this server.</p>
    {:else if available === "error"}
      <p role="alert">Couldn’t check whether DNA-test export is available.</p>
      <button type="button" onclick={() => { checking += 1; }}>Try again</button>
    {/if}
    {#if submission?.state === "uncertain"}
      <p role="alert">Couldn’t confirm the submission. Check Jobs before starting another run. <a href="#jobs">Open Jobs</a></p>
    {:else if submission?.state === "rejected"}
      <p role="alert">{submission.pathNotAllowed ? "The input or output is outside the server’s allowed folders." : "The server rejected these settings. Check the source file and options."}</p>
    {/if}
    <div class="guided-action">
      <div><strong>{selected.length} {selected.length === 1 ? "format" : "formats"}</strong><br>
        <small>Nothing is uploaded to a DNA-testing site.</small></div>
      {#if submission?.state === "submitted"}
        <a class="primary" href={jobLink(submission.id)}>View job</a>
      {:else}
        <button class="primary" type="submit" disabled={!params || locked || available !== "ready"}>
          {submission?.state === "pending" ? "Starting…" : "Make the files"}
        </button>
      {/if}
    </div>
  </form>
</article>
