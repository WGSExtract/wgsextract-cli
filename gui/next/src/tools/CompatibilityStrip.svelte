<script lang="ts">
  import { formatList, message } from "../locale.ts";
  import type { Description, Capabilities } from "./api.ts";
  import { recipeCompatibility } from "./compatibility.ts";
  import PreviousRecipeResult from "./PreviousRecipeResult.svelte";
  import type { GenomeFile } from "../library.ts";
  import { sourcePath } from "./context.ts";

  let {
    operation,
    slug,
    roles,
    file,
    revision,
    hardware,
  }: {
    operation: Description;
    slug?: string;
    roles?: readonly string[];
    file?: GenomeFile;
    revision: string;
    hardware?: Capabilities;
  } = $props();
  const compatibility = $derived(recipeCompatibility(operation.op, operation.params, roles, slug));
  const build = $derived(file?.build);
  const machine = $derived(hardware?.architecture);
  const gpu = $derived(hardware?.gpu);
</script>

{#if compatibility}
  <section aria-label={message("next.recipe.compatibility")} class="compatibility">
    <dl>
      {#if compatibility.formats.length}
        <div>
          <dt>{message("next.recipe.inputs")}</dt>
          <dd>{formatList(compatibility.formats)}</dd>
        </div>
      {/if}
      {#if build}
        <div>
          <dt>{message("next.recipe.sourceBuild")}</dt>
          <dd>{build}</dd>
        </div>
      {/if}
      {#if compatibility.builds.length}
        <div>
          <dt>{message("next.recipe.buildChoices")}</dt>
          <dd>{formatList(compatibility.builds)}</dd>
        </div>
      {/if}
      {#if compatibility.platforms.length}
        <div>
          <dt>{message("next.recipe.platformChoices")}</dt>
          <dd>{formatList(compatibility.platforms)}</dd>
        </div>
      {/if}
      {#if operation.params.properties.gpu && machine}
        <div>
          <dt>{message("next.recipe.thisComputer")}</dt>
          <dd>{machine}{gpu && gpu !== "none" ? ` · ${gpu}` : ""}</dd>
        </div>
      {/if}
    </dl>
    <p>{message("next.recipe.checkCompatibility")}</p>
  </section>
{/if}
<PreviousRecipeResult {file} source={file && sourcePath(file)} op={operation.op} refresh={revision} />

<style>
  .compatibility {
    border-block: 1px solid var(--c-border);
    padding-block: var(--sp-2);
    font-size: 12px;
    color: var(--c-text-2);
    overflow-wrap: anywhere;
  }
  dl {
    display: flex;
    flex-wrap: wrap;
    gap: 4px 18px;
  }
  dl,
  dd,
  p {
    margin: 0;
  }
  dt,
  dd {
    display: inline;
  }
  dt {
    color: var(--c-text);
    font-weight: 650;
    margin-inline-end: 5px;
  }
</style>
