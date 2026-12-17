import { yDnaSexGatePolicy } from "../../../app/shared/policy.ts";
import { desktopFetch } from "../desktop-api.ts";
import type { Job } from "../jobs/api.ts";
import { bytes, duration } from "../jobs/format.ts";
import type { DownloadConsent } from "../jobs/consent.ts";
import { downloadReference, type DownloadSelection } from "../references/api.ts";
import { historicYResultNotice, yDnaOperations, type YResultJob } from "../sample-sex.ts";
import { describe, estimate, newJobId, type Diagnostic, type Estimate } from "../tools/api.ts";
import { downloadTarget, selectionFor } from "../tools/public-data.ts";
import {
  analysisItem,
  analyses,
  analysisTotals,
  currentResult,
  missingGenome,
  type AnalysisChoice,
} from "./analyses.ts";
import { downloadDisclosure } from "./consent.ts";
import type { BatchItem, BatchPlan, BatchPreparation } from "./plan.ts";
import { waitForBatchJob } from "./run.svelte.ts";
import { batchText as t } from "./strings.ts";

type Analysis = (typeof analyses)[number];
type Receipt = { op: string; params: Record<string, unknown>; current: boolean };
type Transfer = { selection: DownloadSelection; consent: DownloadConsent; completed?: Promise<void> };
class BlockedDownload extends Error {}

function formattedTotal(total: { known: number; count: number; unknown: number }, format: (value: number) => string) {
  if (!total.count || total.known <= 0) return undefined;
  const known = format(total.known);
  return total.unknown ? t.total(known, t.unknown(total.unknown)) : known;
}

function formattedTime(time: ReturnType<typeof analysisTotals>["time"]) {
  if (!time.count) return undefined;
  const hours = (value: number) => duration(value * 3_600);
  const known = !Number.isFinite(time.upper)
    ? t.atLeast(hours(time.lower))
    : time.lower
      ? t.timeRange(hours(time.lower), hours(time.upper))
      : t.upTo(hours(time.upper));
  return time.unknown ? t.total(known, t.unknown(time.unknown)) : known;
}

async function lookup<T>(path: `/api/${string}` | `/v1/${string}`, signal: AbortSignal): Promise<T> {
  const response = await desktopFetch(path, { signal });
  if (!response.ok) throw new Error(t.savedUnavailable);
  return response.json() as Promise<T>;
}

async function mapLimited<T, R>(values: T[], work: (value: T) => Promise<R>) {
  const results: R[] = [];
  const entries = values.entries();
  await Promise.all(
    Array.from({ length: Math.min(values.length, 3) }, async () => {
      for (const [index, value] of entries) {
        results[index] = await work(value);
      }
    })
  );
  return results;
}

function install(transfer: Transfer, { signal, track }: BatchPreparation) {
  return (transfer.completed ??= (async () => {
    signal.throwIfAborted();
    const approval = transfer.consent.approval;
    const result = await downloadReference(transfer.selection, approval, AbortSignal.timeout(45_000)).catch(
      async (error: unknown) => {
        if (approval && signal.aborted) await track(approval);
        throw error;
      }
    );
    if (result.kind === "installed") return;
    if (result.kind === "uncertain" && approval) await track(approval);
    if (result.kind !== "started") throw new Error(t.downloadChanged);
    await track(result.id);
    try {
      const finished = await waitForBatchJob(result.id, signal);
      if (finished.status === "succeeded") return;
    } catch {
      /* A missing terminal receipt is not a successful install. */
    }
    throw new Error(t.downloadFailed);
  })());
}

async function prepareDownloads(transfers: Transfer[], control: BatchPreparation) {
  const results = await Promise.allSettled(transfers.map((entry) => install(entry, control)));
  const failure = results.find((result) => result.status === "rejected");
  if (failure) throw failure.reason as unknown;
}

export async function reviewAnalyses(
  analysis: Analysis,
  choices: AnalysisChoice[],
  jobs: readonly Job[],
  rerun: boolean,
  signal: AbortSignal
): Promise<BatchPlan> {
  const ancestryPanel: DownloadSelection = { kind: "ancestry", id: "hgdp1kg-v1", label: t.ancestry };
  const schema = await describe(analysis.op, signal).catch(() => undefined);
  if (!schema?.params?.properties?.input || !schema.params.properties.outdir || schema.op !== analysis.op)
    throw new Error(t.operationUnavailable);
  const selected = choices.flatMap((choice) => {
    const item = analysisItem(analysis, choice);
    return item?.eligibility.kind === "eligible" ? [{ choice, item, eligibility: item.eligibility }] : [];
  });
  const checkedTransfers = new Map<string, Promise<Transfer | undefined>>();
  function review(selection: DownloadSelection) {
    const key = `${selection.kind}:${selection.id}`;
    let response = checkedTransfers.get(key);
    if (!response) {
      response = downloadReference(selection, undefined, signal).then((result) => {
        if (result.kind === "installed") return;
        if (result.kind === "review" && result.consent.mode === "blocked") {
          throw new BlockedDownload(
            t.offlineData(t.downloadPart(result.consent.files.join(", "), result.consent.origins.join(", ")))
          );
        }
        if (result.kind !== "review" || !result.consent.approval || result.consent.mode === "blocked") {
          throw new Error(t.missingData);
        }
        return { selection, consent: result.consent };
      });
      checkedTransfers.set(key, response);
    }
    return response;
  }

  const existing = new Map<string, string>();
  const notes: string[] = [];
  if (!rerun) {
    const candidates = jobs
      .filter((job) => job.status === "succeeded" && job.op === analysis.op)
      .sort((a, b) => (b.finished ?? b.created).localeCompare(a.finished ?? a.created));
    const remaining = new Map(
      selected.map(({ item, choice, eligibility }) => [eligibility.params.input, { item, choice }])
    );
    for (const { id } of candidates) {
      signal.throwIfAborted();
      if (!remaining.size) break;
      try {
        const job = await lookup<YResultJob & { params?: { input?: string } }>(
          `/v1/jobs/${encodeURIComponent(id)}?full=1`,
          signal
        );
        const input = job.params?.input;
        const chosen = input && remaining.get(input);
        if (!chosen || historicYResultNotice(job, chosen.choice.person, chosen.choice.source?.file)) continue;
        const { item } = chosen;
        const receipt = await lookup<Receipt>(`/api/next/jobs/${encodeURIComponent(id)}/current`, signal);
        if (currentResult(item, receipt, schema.params)) {
          existing.set(item.id, id);
          remaining.delete(input);
        }
      } catch {
        if (!notes.length) notes.push(t.savedUnavailable);
      }
    }
  }

  const checked = await mapLimited(
    selected,
    async ({
      item,
      choice,
      eligibility,
    }): Promise<{
      item: BatchItem;
      estimate?: Estimate;
      transfers?: Transfer[];
    }> => {
      signal.throwIfAborted();
      const saved = existing.get(item.id);
      if (saved)
        return {
          item: {
            ...item,
            savedHref: analysis.resultHref(saved),
            eligibility: { kind: "redundant", reason: t.current },
          },
        };
      const blocked = (reason: string, diagnostic?: Partial<Diagnostic>): { item: BatchItem } => ({
        item: { ...item, eligibility: { kind: "decision", reason, ...(diagnostic ? { diagnostic } : {}) } },
      });
      const input = eligibility.params.input;
      if (typeof input !== "string") return blocked(t.checkFailed);
      const jobId = newJobId();
      const params = { ...eligibility.params, network: "off" };
      const check = await estimate(analysis.op, params, signal, { id: jobId, origin: { surface: "batch" } }).catch(
        () => undefined
      );
      if (!check) return blocked(t.checkFailed);
      const genome = missingGenome(analysis, choice, check);
      const needs: DownloadSelection[] = [
        ...(genome ? [{ kind: "reference" as const, id: genome, label: genome }] : []),
        ...(analysis.ancestryPanel ? [ancestryPanel] : []),
      ];
      const extraNeeds = new Map<string, DownloadSelection>();
      if (!check.ready) {
        const errors = check.diagnostics.filter(({ severity }) => severity !== "warning");
        const unresolved = errors.filter((diagnostic) => {
          if (diagnostic.code === "reference_unconfirmed" && genome) return false;
          const target = downloadTarget(diagnostic);
          if (target) {
            if (analysis.ancestryPanel && target.kind === "analysis" && target.id === "ancestry/admixture") {
              return false;
            }
            if (target.kind === "resource" || target.kind === "reference") {
              extraNeeds.set(`${target.kind}:${target.id}`, selectionFor(target));
              return false;
            }
          }
          return true;
        });
        if (!errors.length || unresolved.length) {
          return blocked(
            unresolved.map(({ message }) => message).join(" ") || t.checkFailed,
            unresolved[0] ?? errors[0]
          );
        }
      }
      for (const selection of extraNeeds.values()) {
        if (!needs.some((entry) => entry.kind === selection.kind && entry.id === selection.id)) {
          needs.push(selection);
        }
      }
      let transfers: Transfer[];
      try {
        transfers = (await Promise.all(needs.map(review))).filter((entry) => entry !== undefined);
      } catch (error) {
        return blocked(error instanceof BlockedDownload ? error.message : t.missingData);
      }
      return {
        item: {
          ...item,
          warning: yDnaOperations.has(analysis.op)
            ? check.diagnostics.find(({ code }) => code === yDnaSexGatePolicy().unknown_warning_code)?.message
            : item.warning,
          eligibility: {
            ...eligibility,
            params,
            jobId,
            query: schema.kind === "query",
            prepare: transfers.length ? (control) => prepareDownloads(transfers, control) : undefined,
          },
        },
        estimate: check,
        transfers,
      };
    }
  );
  const transfers = [...new Set(checked.flatMap(({ transfers }) => transfers ?? []))];
  const items = checked.map(({ item }) => item);
  const totals = analysisTotals(
    checked.filter(({ item }) => item.eligibility.kind === "eligible").map(({ estimate }) => estimate)
  );
  const skipped = existing.size;
  const estimateRows = items.some(({ eligibility }) => eligibility.kind === "eligible")
    ? [
        { label: t.localTime, value: formattedTime(totals.time) },
        { label: t.localOutput, value: formattedTotal(totals.output, bytes) },
        { label: t.localTemp, value: formattedTotal(totals.temp, bytes) },
      ].filter((row): row is { label: string; value: string } => Boolean(row.value))
    : [];
  return {
    title: t.confirm(analysis.title),
    activity: analysis.title,
    explanation: t.explanation,
    items,
    notes,
    durableAnalysis: ["lineage/mt", "lineage/y", "microarray/make"].includes(analysis.op) ? analysis.op : undefined,
    staleReason: t.sourceChanged,
    skippedLabel: t.skipped(skipped),
    estimates: estimateRows.length ? estimateRows : undefined,
    consent: transfers.length ? downloadDisclosure(transfers.map(({ consent }) => consent)) : undefined,
  };
}
