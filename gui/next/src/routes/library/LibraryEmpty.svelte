<script lang="ts">
  import { Plus } from "@lucide/svelte";
  import StateEmpty from "../../components/StateEmpty.svelte";

  let { canAdd }: { canAdd: boolean } = $props();
</script>

<StateEmpty
  title="Add your first genome"
  description="A BAM, CRAM, FASTQ or VCF file, or raw data from 23andMe, AncestryDNA or a similar test. Files stay where they are."
>
  {#snippet actions()}
    {#if canAdd}<a class="ui-button" data-kind="primary" href="#add">
        <Plus size={16} aria-hidden="true" />Add files
      </a>{/if}
    <a class="ui-button" href="#references/examples">Try an example</a>
  {/snippet}
</StateEmpty>
