<script lang="ts">
  import { message } from "../../locale.ts";
  import { Plus } from "@lucide/svelte";
  import StateEmpty from "../../components/StateEmpty.svelte";

  let { canAdd }: { canAdd: boolean } = $props();
</script>

<StateEmpty
  title={message("next.ui.routes.libraryEmpty.add-your-first-genome")}
  description={message("next.ui.routes.libraryEmpty.a-bam-cram-fastq-or-vcf")}
>
  {#snippet actions()}
    {#if canAdd}<a class="ui-button" data-kind="primary" href="/next/add">
        <Plus size={16} aria-hidden="true" />{message("next.ui.routes.libraryEmpty.add-files")}
      </a>{/if}
    <a class="ui-button" href="/next/references/examples">{message("next.ui.routes.libraryEmpty.try-an-example")}</a>
  {/snippet}
</StateEmpty>
