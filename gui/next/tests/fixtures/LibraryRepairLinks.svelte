<script lang="ts">
  import BatchTasks from "../../src/batch/BatchTasks.svelte";
  import { createBatchRun } from "../../src/batch/run.svelte.ts";
  import BatchOutcomes from "../../src/batch/BatchOutcomes.svelte";
  import BatchSheet from "../../src/batch/BatchSheet.svelte";
  import { createJobsApi, type Job } from "../../src/jobs/api.ts";
  import { createJobsStore } from "../../src/jobs/store.svelte.ts";
  import type { GenomeFile, Person } from "../../src/library.ts";
  import PersonCalcStatus from "../../src/routes/library/PersonCalcStatus.svelte";
  import PersonJobFailure from "../../src/routes/library/PersonJobFailure.svelte";
  import type { Diagnostic } from "../../src/tools/api.ts";

  let { surface, person, file }: { surface: string; person?: Person; file: GenomeFile } = $props();
  const diagnostic = $derived({
    code: "index_missing",
    severity: "error",
    message: "Missing synthetic index.",
    repair: { op: "reads/index", path: file.location ?? "", params: { input: file.location ?? "" } },
  } satisfies Diagnostic);
  const job: Job = $derived({
    id: "repair-failed",
    op: "qc/coverage",
    status: "failed",
    created: "2026-01-01T00:00:00Z",
    inputs: { paths: [file.location ?? ""] },
    error: surface.endsWith("legacy") ? { message: "Missing synthetic index.", repair_op: "reads/index" } : diagnostic,
  });
  const store = createJobsStore(createJobsApi(false, () => "fixture"));
  const item = $derived({
    id: file.id,
    sourceKey: file.id,
    label: file.name,
    person,
    eligibility: {
      kind: "eligible" as const,
      op: "qc/coverage",
      params: { input: file.location ?? "" },
      creates: "Coverage",
    },
  });
  const batch = createBatchRun(
    () => new Map(),
    () => {},
    () => true,
    async () => {}
  );
  const people = $derived(person ? [person] : []);
  const unassigned = $derived(person ? [] : [file]);
</script>

{#if surface.startsWith("person-job") && person}
  <PersonJobFailure {job} {store} {person} />
{:else if surface === "calc"}
  <PersonCalcStatus
    op="qc/coverage"
    repairContext={{ person, file }}
    error={{ diagnostic, fallback: "Failed", needsReferenceData: false }}
  />
{:else if surface === "batch-tasks"}
  <BatchTasks
    {people}
    {unassigned}
    jobs={new Map()}
    batch={{ ...batch, outcomes: [{ item, state: "failed", diagnostic }], succeeded: 0 }}
    confirm={() => {}}
    openRequest={undefined}
  />
{:else if surface === "batch-sheet"}
  <BatchSheet
    {people}
    {unassigned}
    plan={{
      title: "Synthetic repairs",
      activity: "Repairing",
      explanation: "Synthetic files",
      items: [{ ...item, eligibility: { kind: "decision", reason: "Index missing", diagnostic } }],
    }}
    close={() => {}}
    submit={() => {}}
  />
{:else}
  <BatchOutcomes
    {people}
    {unassigned}
    succeeded={0}
    outcomes={[{ item, state: "failed", ...(surface.startsWith("batch-job") ? { job } : { diagnostic }) }]}
  />
{/if}
