<script lang="ts">
  import { ExternalLink as ExternalIcon } from "@lucide/svelte";
  import { HIRISPLEX_CALCULATOR_URL } from "../../../app/shared/learn-doc-links.ts";
  import { message } from "../locale.ts";
  import ExternalLink from "../routes/learn/ExternalLink.svelte";
</script>

<div class="hirisplex-disclosure">
  <p>{message("next.guided.hirisplex.disclosure")}</p>
  <p>{message("next.guided.hirisplex.predictions")}</p>
  <ExternalLink href={HIRISPLEX_CALCULATOR_URL} button>
    {message("next.guided.hirisplex.openCalculator")}
    <ExternalIcon size={16} aria-hidden="true" />
  </ExternalLink>
</div>

<style>
  p {
    margin: 0 0 var(--sp-2);
  }
</style>
