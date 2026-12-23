<script lang="ts">
  import type { Snippet } from "svelte";
  import StateNotice from "../components/StateNotice.svelte";
  import { message } from "../locale.ts";
  import { currentRoute } from "../router.ts";
  import AllowFolderShortcut from "../settings/AllowFolderShortcut.svelte";
  import { desktopToken } from "../settings/api.ts";
  import { dependencyTarget } from "../settings/dependency-route.ts";
  import type { Diagnostic } from "../tools/api.ts";
  import { repairTarget, type RepairContext } from "../tools/context.ts";
  import { diagnosticAdvice, plainFailure, type FailureAdvice } from "./failure-advice.ts";
  import { jobsText } from "./text.ts";

  let {
    diagnostic,
    repairContext,
    advice,
    op = "",
    fallback,
    inline,
    announce,
    kind = "failed",
    actions,
    onFolderAllowed,
  }: {
    diagnostic?: Partial<Diagnostic>;
    repairContext?: RepairContext;
    advice?: FailureAdvice;
    op?: string;
    fallback?: string;
    inline?: boolean;
    announce?: "alert" | "status";
    kind?: "failed" | "interrupted" | "info";
    actions?: Snippet;
    onFolderAllowed?: () => void;
  } = $props();
  const explanation = $derived(diagnosticAdvice(diagnostic, advice));
  const title = $derived(plainFailure(diagnostic, advice, fallback ?? jobsText.unknownDiagnostic));
  const repair = $derived(diagnostic && repairTarget(diagnostic, op, repairContext));
  const allowFolder = $derived(
    diagnostic?.code === "path_not_allowed" && diagnostic.field === "outdir" && diagnostic.path
      ? diagnostic.path
      : undefined
  );
  const dependency = $derived(
    diagnostic?.code && diagnostic.message && desktopToken()
      ? dependencyTarget({ ...diagnostic, code: diagnostic.code, message: diagnostic.message }, currentRoute())
      : undefined
  );
  const datasetLabel = $derived(
    (diagnostic?.code === "analysis_data_missing" || diagnostic?.code === "public_data_missing") &&
      diagnostic?.download?.label
      ? diagnostic.download.label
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
  description={datasetLabel ||
  explanation?.help ||
  (diagnostic?.message && diagnostic.message !== title) ||
  diagnostic?.code
    ? details
    : undefined}
  actions={link || allowFolder || actions ? fixes : undefined}
/>

{#snippet details()}
  {#if datasetLabel}<p class="failure-dataset"><strong>{datasetLabel}</strong></p>{/if}
  {#if explanation?.help}<p>{explanation.help}</p>{/if}
  {#if (diagnostic?.message && diagnostic.message !== title) || diagnostic?.code}
    <details>
      <summary>{message("next.jobs.failure.technical")}</summary>
      <p>{diagnostic.message !== title ? diagnostic.message : ""}{diagnostic.code ? ` (${diagnostic.code})` : ""}</p>
    </details>
  {/if}
{/snippet}

{#snippet fixes()}
  {#if allowFolder}
    <AllowFolderShortcut
      defaultPath={allowFolder}
      label={message("next.jobs.allowLabFolder")}
      onAllowed={() => onFolderAllowed?.()}
    />
  {/if}
  {#if link}<a class="ui-button" data-size="small" href={link.href} onclick={repair?.remember}>{link.label}</a>{/if}
  {@render actions?.()}
{/snippet}

<style>
  p {
    margin: 0;
    overflow-wrap: anywhere;
  }
</style>
