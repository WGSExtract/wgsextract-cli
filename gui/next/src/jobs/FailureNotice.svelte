<script lang="ts">
  import type { Snippet } from "svelte";
  import StateNotice from "../components/StateNotice.svelte";
  import { message } from "../locale.ts";
  import { currentRoute } from "../router.ts";
  import { desktopToken } from "../settings/api.ts";
  import { dependencyTarget } from "../settings/dependency-route.ts";
  import type { Diagnostic } from "../tools/api.ts";
  import { repairTarget } from "../tools/context.ts";
  import { diagnosticAdvice, plainFailure, type FailureAdvice } from "./failure-advice.ts";
  import { jobsText } from "./text.ts";

  let {
    diagnostic,
    advice,
    op = "",
    fallback,
    inline,
    announce,
    kind = "failed",
    actions,
  }: {
    diagnostic?: Partial<Diagnostic>;
    advice?: FailureAdvice;
    op?: string;
    fallback?: string;
    inline?: boolean;
    announce?: "alert" | "status";
    kind?: "failed" | "interrupted" | "info";
    actions?: Snippet;
  } = $props();
  const explanation = $derived(diagnosticAdvice(diagnostic, advice));
  const title = $derived(plainFailure(diagnostic, advice, fallback ?? jobsText.unknownDiagnostic));
  const repair = $derived(diagnostic && repairTarget(diagnostic, op));
  const dependency = $derived(
    diagnostic?.code && diagnostic.message && desktopToken()
      ? dependencyTarget({ ...diagnostic, code: diagnostic.code, message: diagnostic.message }, currentRoute())
      : undefined
  );
  const link = $derived(
    repair ||
      dependency ||
      (explanation?.href && explanation.label ? { href: explanation.href, label: explanation.label } : undefined)
  );
</script>

<StateNotice
  {inline}
  {kind}
  {title}
  {announce}
  description={explanation?.help || (diagnostic?.message && diagnostic.message !== title) || diagnostic?.code
    ? details
    : undefined}
  actions={link || actions ? fixes : undefined}
/>

{#snippet details()}
  {#if explanation?.help}<p>{explanation.help}</p>{/if}
  {#if (diagnostic?.message && diagnostic.message !== title) || diagnostic?.code}
    <details>
      <summary>{message("next.jobs.failure.technical")}</summary>
      <p>{diagnostic.message !== title ? diagnostic.message : ""}{diagnostic.code ? ` (${diagnostic.code})` : ""}</p>
    </details>
  {/if}
{/snippet}

{#snippet fixes()}
  {#if link}<a class="ui-button" data-size="small" href={link.href} onclick={repair?.remember}>{link.label}</a>{/if}
  {@render actions?.()}
{/snippet}

<style>
  p {
    margin: 0;
    overflow-wrap: anywhere;
  }
</style>
