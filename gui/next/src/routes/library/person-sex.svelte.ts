import { onDestroy, untrack } from "svelte";
import { SvelteSet } from "svelte/reactivity";
import { active } from "../../jobs/api.ts";
import type { JobsStore } from "../../jobs/store.svelte.ts";
import { message } from "../../locale.ts";
import type { Person } from "../../library.ts";
import { sampleSex } from "../../sample-sex.ts";
import { toolTaskHref } from "../../tasks/routes.ts";
import { ApiError, lookupJob, newJobId, start, type ToolJob } from "../../tools/api.ts";
import {
  activeSexDetectJob,
  bestSexDetectionSource,
  hasAttemptedAutoSexDetect,
  markAutoSexDetectAttempted,
  needsAutoSexDetection,
  observedSexFromJobResult,
  SAMPLE_DETECT_SEX_OP,
  sexDetectAttemptKey,
  sexDetectParams,
} from "./person-sex-detect.ts";

interface ActiveRun {
  token: number;
  personId: string;
  jobId: string;
  manual: boolean;
}

export function createPersonSex(options: {
  person: () => Person;
  canDetect: () => boolean;
  jobs: () => JobsStore;
  refreshLibrary: () => void;
  onSubmitted: (id: string) => void;
}) {
  const person = $derived(options.person());
  const canDetect = $derived(options.canDetect());
  const jobs = $derived(options.jobs());
  const fact = $derived(sampleSex(person));
  const sexKnown = $derived(Boolean(fact && fact.value && fact.value !== "Unknown"));
  const choices = $derived(
    person.files.filter(
      (file) => file.path && file.status !== "being_made" && file.status !== "online_only" && file.tag !== "FASTQ"
    )
  );
  const correctionHref = $derived(
    choices.length
      ? toolTaskHref("sample-facts", {
          person,
          file: choices.length === 1 ? choices[0] : undefined,
          op: "library/facts/set",
        })
      : undefined
  );
  const candidate = $derived(canDetect ? bestSexDetectionSource(person) : undefined);
  const runningStoreJob = $derived(
    candidate?.path ? activeSexDetectJob(jobs.jobs.values(), candidate.path) : undefined
  );

  let runSeq = 0;
  let activeRun = $state<ActiveRun | null>(null);
  let statusMessage = $state("");
  let errorMessage = $state("");
  let mounted = true;
  const settledTokens = new SvelteSet<number>();

  const busy = $derived(Boolean((activeRun && activeRun.personId === person.id) || runningStoreJob));
  onDestroy(() => {
    mounted = false;
  });

  let lastPersonId = "";
  $effect(() => {
    const id = person.id;
    if (id === lastPersonId) return;
    lastPersonId = id;
    statusMessage = "";
    errorMessage = "";
  });

  async function inspectManualOutcome(run: ActiveRun, inlineResult?: ToolJob["result"]) {
    let result = inlineResult;
    if (!result) {
      try {
        const detail = await lookupJob(run.jobId, AbortSignal.timeout(15_000));
        result = detail.result;
      } catch {
        return;
      }
    }
    const observed = observedSexFromJobResult(result);
    if (mounted && person.id === run.personId && run.token === runSeq && observed === "Unknown") {
      statusMessage = message("next.ui.routes.personSex.determine-inconclusive");
    }
  }

  function finishRun(run: ActiveRun, status: string, inlineResult?: ToolJob["result"], failureMessage?: string) {
    if (settledTokens.has(run.token)) return;
    settledTokens.add(run.token);
    if (activeRun?.token === run.token) activeRun = null;
    if (status === "succeeded") {
      options.refreshLibrary();
      if (run.manual) {
        void inspectManualOutcome(run, inlineResult);
      }
      return;
    }
    if (mounted && run.manual && person.id === run.personId && run.token === runSeq) {
      errorMessage = failureMessage || message("next.ui.routes.personSex.determine-failed");
    }
  }

  $effect(() => {
    const run = activeRun;
    if (!run) return;
    void jobs.updated;
    const job = jobs.jobs.get(run.jobId);
    if (!job || active(job)) return;
    untrack(() => {
      finishRun(run, job.status, job.result, job.error?.message);
    });
  });

  async function runDetect(manual: boolean) {
    const file = candidate;
    const personId = person.id;
    const personName = person.name;
    if (!canDetect || !file?.path) return;
    if (busy) return;

    markAutoSexDetectAttempted(sexDetectAttemptKey(personId, file));
    statusMessage = "";
    errorMessage = "";

    const token = ++runSeq;
    const jobId = newJobId();
    const run: ActiveRun = { token, personId, jobId, manual };
    activeRun = run;

    try {
      const receipt = await start(SAMPLE_DETECT_SEX_OP, sexDetectParams(file), jobId, AbortSignal.timeout(30_000), {
        surface: "person",
        people: [personName],
      });
      const id = receipt?.id || jobId;
      const submittedRun: ActiveRun = { token, personId, jobId: id, manual };
      if (mounted && person.id === personId && activeRun?.token === token) {
        activeRun = submittedRun;
      }
      options.onSubmitted(id);
      await jobs.refresh();
      const settled = jobs.jobs.get(id);
      if (settled && !active(settled)) {
        finishRun(submittedRun, settled.status, settled.result, settled.error?.message);
      }
    } catch (reason) {
      if (activeRun?.token === token) activeRun = null;
      if (mounted && manual && person.id === personId && token === runSeq) {
        errorMessage =
          reason instanceof ApiError && reason.message
            ? reason.message
            : message("next.ui.routes.personSex.determine-failed");
      }
    }
  }

  $effect(() => {
    if (!canDetect || !candidate || !needsAutoSexDetection(person)) return;
    if (jobs.loading || jobs.disconnected || jobs.updated === undefined) return;
    if (busy) return;
    const key = sexDetectAttemptKey(person.id, candidate);
    if (hasAttemptedAutoSexDetect(key)) return;
    untrack(() => {
      void runDetect(false);
    });
  });

  return {
    get fact() {
      return fact;
    },
    get canDetect() {
      return Boolean(candidate);
    },
    get detectLabel() {
      return message(
        sexKnown ? "next.ui.routes.personSex.redetermine-sample-sex" : "next.ui.routes.personSex.determine-sample-sex"
      );
    },
    get correctionHref() {
      return correctionHref;
    },
    get busy() {
      return busy;
    },
    get statusMessage() {
      return statusMessage;
    },
    get errorMessage() {
      return errorMessage;
    },
    detect: () => runDetect(true),
  };
}
