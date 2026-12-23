<script lang="ts">
  import { message } from "../../locale.ts";
  import { Plus, UserPlus } from "@lucide/svelte";
  import StateEmpty from "../../components/StateEmpty.svelte";

  let {
    canAdd,
    createPerson,
    incomplete = false,
  }: { canAdd: boolean; createPerson?: () => void; incomplete?: boolean } = $props();
</script>

<StateEmpty
  title={message(incomplete ? "next.library.limit.notListed" : "next.ui.routes.libraryEmpty.add-your-first-genome")}
  description={incomplete ? undefined : message("next.ui.routes.libraryEmpty.a-bam-cram-fastq-or-vcf")}
>
  {#snippet actions()}
    {#if canAdd}<a class="ui-button" data-kind="primary" href="/next/add">
        <Plus size={16} aria-hidden="true" />{message("next.ui.routes.libraryEmpty.add-files")}
      </a>{/if}
    {#if canAdd && createPerson}<button type="button" class="ui-button" onclick={createPerson}>
        <UserPlus size={16} aria-hidden="true" />{message("next.library.personCreate.action")}
      </button>{/if}
    <a class="ui-button" href="/next/references/examples">{message("next.ui.routes.libraryEmpty.try-an-example")}</a>
  {/snippet}
</StateEmpty>
