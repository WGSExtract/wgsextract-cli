<script lang="ts">
  import { message } from "../../locale.ts";
  import type { Person } from "../../library.ts";
  import { sampleSex, sexSource } from "../../sample-sex.ts";
  import { toolTaskHref } from "../../tasks/routes.ts";

  let { person, editable }: { person: Person; editable: boolean } = $props();
  const fact = $derived(sampleSex(person));
  const reported = $derived(person.files.filter((file) => file.observed_sex));
  const choices = $derived(
    person.files.filter(
      (file) => file.path && file.status !== "being_made" && file.status !== "online_only" && file.tag !== "FASTQ"
    )
  );
  const correctionHref = $derived(
    toolTaskHref("sample-facts", {
      person,
      file: choices.length === 1 ? choices[0] : undefined,
      op: "sample/set",
    })
  );
</script>

<p>
  <strong>{message("next.ui.routes.personSex.sample-sex")}</strong>
  {fact?.value ?? "Unknown"} ({sexSource(fact)}).
  {#if editable && choices.length}<a class="ui-button" data-size="small" href={correctionHref}>
      {message("next.ui.routes.personSex.correct-sample-sex")}
    </a>{/if}
</p>
{#if reported.length}
  <details>
    <summary>{message("next.ui.routes.personSex.sex-evidence-by-file")}</summary>
    <ul>
      {#each reported as file (file.id)}
        <li>
          <bdi>{file.name}</bdi>: {file.observed_sex?.value} ({sexSource(file.observed_sex)}
          {#if file.observed_sex && file.observed_sex.value !== "Unknown"}; {`${file.observed_sex.confidence} ${message(
              "next.ui.routes.personSex.confidence"
            )}`}{/if}).
          {#if file.sex_evidence?.declared}
            {message("next.ui.routes.personSex.declared")} {file.sex_evidence.value}.{/if}
        </li>
      {/each}
    </ul>
  </details>
{/if}

<style>
  p,
  details {
    margin: 4px 0 0;
    font-size: var(--fs-sm, 13px);
  }
  ul {
    padding-inline-start: 1.35em;
  }
  li {
    overflow-wrap: anywhere;
  }
  @media (max-width: 600px) {
    p > a {
      display: flex;
      inline-size: fit-content;
      margin-block-start: var(--sp-1);
    }
  }
</style>
