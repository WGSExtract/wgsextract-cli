import assert from "node:assert/strict";
import test from "node:test";
import { analyses, analysisItem, analysisPeople } from "../src/batch/analyses.ts";
import { groupItems } from "../src/batch/plan.ts";
import type { Job } from "../src/jobs/api.ts";
import { jobTimestamp } from "../src/jobs/format.ts";
import { originLabel } from "../src/jobs/origin.ts";
import { jobSubjects } from "../src/jobs/subjects.ts";
import type { GenomeFile, Person, PersonAvatar } from "../src/library.ts";
import { repairPlan } from "../src/routes/library/repair-plan.ts";
import { searchDestinations } from "../src/search.ts";

const avatar: PersonAvatar = {
  path: "byron.png",
  mtime: 1_760_000_000_000,
  media_type: "image/png",
  etag: "byron-etag",
  removable: true,
};

const makeFile = (id: string, name: string, extra: Partial<GenomeFile> = {}): GenomeFile => ({
  id,
  name,
  path: `/genomes/${name}`,
  location: `/genomes/${name}`,
  tag: "BAM",
  size_gb: 1,
  status: "ready",
  ...extra,
});

const byron: Person = {
  id: "person-byron",
  name: "Byron",
  avatar,
  files: [makeFile("f-byron", "byron.bam", { readiness: { index: "present" } })],
};

const grace: Person = {
  id: "person-grace",
  name: "Grace Hopper",
  files: [makeFile("f-grace", "grace.bam", { readiness: { index: "missing", coordinate_sorted: true } })],
};

test("jobSubjects preserves person avatar via path, location, lineage owner, and unambiguous origin fallback", () => {
  const locationOnly: Person = {
    id: "person-loc",
    name: "Ada",
    avatar: { ...avatar, path: "ada.png", etag: "ada-etag" },
    files: [{ id: "f-ada", name: "ada.cram", location: "/archive/ada.cram", tag: "CRAM", size_gb: 2, status: "ready" }],
  };
  const derivedOutput = makeFile("f-out", "byron_out.vcf.gz", {
    job: "job-lineage",
    source_ids: ["f-byron"],
    person_sources_complete: true,
    tag: "VCF",
  });
  const people = [byron, grace, locationOnly];
  const inventory = [...people.flatMap((p) => p.files), derivedOutput];
  const subjectFor = jobSubjects(people, inventory);

  const byPathJob: Job = {
    id: "job-path",
    op: "info/coverage-sample",
    status: "succeeded",
    created: "2026-12-01T10:00:00Z",
    inputs: { paths: ["/genomes/byron.bam"], sample_selected: false },
  };
  assert.equal(subjectFor(byPathJob).people[0]?.avatar?.etag, "byron-etag");

  const byLocationJob: Job = {
    id: "job-loc",
    op: "info",
    status: "succeeded",
    created: "2026-12-01T10:00:00Z",
    inputs: { paths: ["/archive/ada.cram"], sample_selected: false },
  };
  assert.equal(subjectFor(byLocationJob).people[0]?.avatar?.etag, "ada-etag");

  // Input path moved since the job ran, but Library lineage still knows the owner.
  const lineageFallbackJob: Job = {
    id: "job-lineage",
    op: "call/small",
    status: "succeeded",
    created: "2026-12-01T10:00:00Z",
    inputs: { paths: ["/old-location/byron.bam"], sample_selected: false },
  };
  assert.equal(subjectFor(lineageFallbackJob).people[0]?.id, byron.id);
  assert.equal(subjectFor(lineageFallbackJob).people[0]?.avatar?.etag, "byron-etag");

  // Input path moved and no derived output exists, but origin.people names Byron unambiguously.
  const originFallbackJob: Job = {
    id: "job-origin",
    op: "ancestry/admixture",
    status: "failed",
    created: "2026-12-01T10:00:00Z",
    inputs: { paths: ["/moved/byron.bam"], sample_selected: false },
    origin: { surface: "person", people: ["byron"] },
  };
  assert.equal(subjectFor(originFallbackJob).people[0]?.id, byron.id);
  assert.equal(subjectFor(originFallbackJob).people[0]?.avatar?.etag, "byron-etag");

  // Empty inputs also fall back to unambiguous origin.people.
  const noInputOriginJob: Job = {
    id: "job-no-input-origin",
    op: "lineage/y",
    status: "succeeded",
    created: "2026-12-01T10:00:00Z",
    origin: { surface: "guided", people: ["Byron"] },
  };
  assert.equal(subjectFor(noInputOriginJob).people[0]?.avatar?.etag, "byron-etag");
});

test("jobSubjects respects sample_selected, download lane, and ambiguous origin names", () => {
  const dupA: Person = { id: "dup-a", name: "Alex", avatar, files: [] };
  const dupB: Person = { id: "dup-b", name: "Alex", files: [] };
  const subjectFor = jobSubjects([byron, dupA, dupB], byron.files);

  const sharedSampleJob: Job = {
    id: "job-sample-selected",
    op: "ancestry/admixture",
    status: "succeeded",
    created: "2026-12-01T10:00:00Z",
    inputs: { paths: ["/genomes/byron.bam"], sample_selected: true },
    origin: { surface: "person", people: ["Byron"] },
  };
  assert.deepEqual(subjectFor(sharedSampleJob).people, []);

  const downloadJob: Job = {
    id: "job-download",
    op: "ref/library",
    lane: "download",
    status: "running",
    created: "2026-12-01T10:00:00Z",
    origin: { surface: "person", people: ["Byron"] },
  };
  assert.deepEqual(subjectFor(downloadJob).people, []);

  const ambiguousOriginJob: Job = {
    id: "job-ambiguous",
    op: "info",
    status: "failed",
    created: "2026-12-01T10:00:00Z",
    origin: { surface: "person", people: ["Alex"] },
  };
  assert.deepEqual(subjectFor(ambiguousOriginJob).people, []);
});

test("originLabel prefers live resolved person name over stale recorded origin name", () => {
  const renamed = originLabel({ origin: { surface: "person", people: ["Old Byron"] } }, "Byron II");
  assert.match(renamed, /Byron II/);
  assert.doesNotMatch(renamed, /Old Byron/);

  const unlinked = originLabel({ origin: { surface: "person", people: ["Old Byron"] } });
  assert.match(unlinked, /Old Byron/);
});

test("jobTimestamp falls back from finished to started to created and skips invalid values", () => {
  assert.equal(
    jobTimestamp({
      finished: "2026-12-02T12:00:00Z",
      started: "2026-12-02T11:00:00Z",
      created: "2026-12-02T10:00:00Z",
    }),
    "2026-12-02T12:00:00Z"
  );
  assert.equal(
    jobTimestamp({ started: "2026-12-02T11:00:00Z", created: "2026-12-02T10:00:00Z" }),
    "2026-12-02T11:00:00Z"
  );
  assert.equal(
    jobTimestamp({ finished: "", started: "not-a-date", created: "2026-12-02T10:00:00Z" }),
    "2026-12-02T10:00:00Z"
  );
  assert.equal(jobTimestamp({ finished: "", started: "", created: "" }), undefined);
});

test("batch plans, repair plans, groupItems, and search destinations preserve person avatar metadata", () => {
  const coverage = analyses.find((recipe) => recipe.op === "info/coverage-sample");
  assert.ok(coverage);
  const [byronChoice] = analysisPeople(coverage, [byron]);
  assert.ok(byronChoice);
  const item = analysisItem(coverage, byronChoice);
  assert.ok(item);
  assert.deepEqual(item.person?.avatar, avatar);

  const grouped = groupItems([item]);
  assert.equal(grouped[0]?.person?.id, byron.id);
  assert.deepEqual(grouped[0]?.person?.avatar, avatar);

  const brokenByron: Person = {
    ...byron,
    files: [
      makeFile("f-broken", "broken.bam", {
        status: "needs_fix",
        readiness: { index: "missing", coordinate_sorted: true },
      }),
    ],
  };
  const plan = repairPlan([brokenByron, grace], [], () => undefined);
  assert.deepEqual(plan.items[0]?.person?.avatar, avatar);
  assert.equal(plan.items[1]?.person && Object.hasOwn(plan.items[1].person, "avatar"), false);

  const destinations = searchDestinations([byron, grace], false);
  const byronSearch = destinations.find((entry) => entry.key === `person:${byron.id}`);
  assert.deepEqual(byronSearch?.person?.avatar, avatar);
});
