<script lang="ts">
  import type { GenomeFile, Person } from "../library.ts";
  import OnlineOnlyDialog from "../components/OnlineOnlyDialog.svelte";
  import { formatList } from "../locale.ts";
  import { maternalTool } from "../sample-sex.ts";
  import { text } from "../strings.ts";
  import type { Estimate } from "./api.ts";
  import { formText } from "./form-text.ts";
  import { onlineOnlyConfirmKey, type OnlineOnlyTarget } from "./offline-preflight.ts";

  let {
    blocked,
    warning,
    plan,
    yPerson,
    yFile,
    onlineFiles,
    confirmedKey = $bindable(""),
  }: {
    blocked?: string;
    warning?: string;
    plan?: Estimate;
    yPerson?: Pick<Person, "id" | "name"> | string;
    yFile?: Pick<GenomeFile, "id" | "name"> | string;
    onlineFiles: readonly OnlineOnlyTarget[];
    confirmedKey?: string;
  } = $props();

  let dialog = $state<HTMLDialogElement>();
  let changed = $state(false);
  let pending: (() => void) | undefined;
  const key = $derived(onlineOnlyConfirmKey(onlineFiles, plan?.online_only_references));
  const needsConfirm = $derived(onlineFiles.length > 0 && confirmedKey !== key);
  const names = $derived(formatList(onlineFiles.map(({ name }) => name)));
  // The plan's digest also approves these unconfirmed references, so the dialog names them.
  const references = $derived(plan?.online_only_references ?? []);

  export function confirmOrRun(action: () => void) {
    if (!needsConfirm) {
      action();
      return;
    }
    changed = false;
    pending = action;
    dialog?.showModal();
  }

  /** Asks again even for the same files: the server refused the approved list. */
  export function confirmAgain(action: () => void) {
    confirmedKey = "";
    if (!needsConfirm) return;
    pending = action;
    changed = true;
    dialog?.showModal();
  }

  function proceed() {
    confirmedKey = key;
    const action = pending;
    pending = undefined;
    action?.();
  }
</script>

{#if blocked}
  <aside class="notice" role="status">
    <div>
      <strong>{formText.yDnaAnalysisIsUnavailable}</strong>
      <p>{blocked}</p>
    </div>
    <a class="ui-button" data-size="small" href={maternalTool(yPerson, yFile)}>
      {formText.useMtdnaInstead}
    </a>
  </aside>
{:else if warning && !plan?.diagnostics.some(({ code }) => code === "y_sex_forced")}
  <p role="status">{warning}</p>
{/if}
{#if needsConfirm}<p role="status">{text.makeAvailableFirst(names)}</p>{/if}
{#if onlineFiles.length}
  <OnlineOnlyDialog bind:dialog name={names} {references} {changed} confirm={proceed} />
{/if}
