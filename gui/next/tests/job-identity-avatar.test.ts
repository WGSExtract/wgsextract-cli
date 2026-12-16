import assert from "node:assert/strict";
import test from "node:test";
import { analyses, analysisItem, analysisPeople } from "../src/batch/analyses.ts";
import { groupItems } from "../src/batch/plan.ts";
import { groupJobs, type Job } from "../src/jobs/api.ts";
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

test("jobSubjects preserves person avatar via path, location, and verified Library lineage", () => {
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
    op: "inspect",
    status: "succeeded",
    created: "2026-12-01T10:00:00Z",
    inputs: { paths: ["/archive/ada.cram"], sample_selected: false },
  };
  assert.equal(subjectFor(byLocationJob).people[0]?.avatar?.etag, "ada-etag");

  // Input path moved since the job ran, but verified Library lineage still knows the owner.
  const lineageFallbackJob: Job = {
    id: "job-lineage",
    op: "call/small",
    status: "succeeded",
    created: "2026-12-01T10:00:00Z",
    inputs: { paths: ["/old-location/byron.bam"], sample_selected: false },
  };
  assert.equal(subjectFor(lineageFallbackJob).people[0]?.id, byron.id);
  assert.equal(subjectFor(lineageFallbackJob).people[0]?.avatar?.etag, "byron-etag");
});

test("jobSubjects never attaches historical jobs by display name alone after name reuse or removal", () => {
  // Original Byron was removed; a different person named "Byron" was later added with a different photo.
  const newByron: Person = {
    id: "person-byron-new",
    name: "Byron",
    avatar: { ...avatar, path: "new-byron.png", etag: "new-byron-etag" },
    files: [makeFile("f-new-byron", "new-byron.bam")],
  };
  const subjectFor = jobSubjects([newByron, grace], [...newByron.files, ...grace.files]);

  const oldMovedJob: Job = {
    id: "job-old-byron-moved",
    op: "ancestry/admixture",
    status: "failed",
    created: "2026-12-01T10:00:00Z",
    inputs: { paths: ["/removed-folder/old-byron.bam"], sample_selected: false },
    origin: { surface: "person", people: ["Byron"] },
  };
  assert.deepEqual(subjectFor(oldMovedJob).people, []);

  const oldNoInputsJob: Job = {
    id: "job-old-byron-empty",
    op: "lineage/y",
    status: "succeeded",
    created: "2026-12-01T10:00:00Z",
    origin: { surface: "person", people: ["Byron"] },
  };
  assert.deepEqual(subjectFor(oldNoInputsJob).people, []);

  const sharedSampleJob: Job = {
    id: "job-sample-selected",
    op: "ancestry/admixture",
    status: "succeeded",
    created: "2026-12-01T10:00:00Z",
    inputs: { paths: ["/genomes/new-byron.bam"], sample_selected: true },
    origin: { surface: "person", people: ["Byron"] },
  };
  assert.deepEqual(subjectFor(sharedSampleJob).people, []);
});

test("originLabel preserves the recorded launch page even when another person owns the input file", () => {
  const crossPerson = originLabel({ origin: { surface: "person", people: ["Alice"] } }, "Bob");
  assert.match(crossPerson, /Alice/);
  assert.doesNotMatch(crossPerson, /Bob/);

  const fallback = originLabel({ origin: { surface: "person" } }, "Bob");
  assert.match(fallback, /Bob/);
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

test("groupJobs sorts history chronologically by displayed timestamp (finished ?? started ?? created)", () => {
  const mondayCreatedWednesdayStarted: Job = {
    id: "job-mon-wed",
    op: "reads/index",
    status: "cancelled",
    created: "2026-12-07T08:00:00Z",
    started: "2026-12-09T09:00:00Z",
  };
  const tuesdayJob: Job = {
    id: "job-tue",
    op: "inspect",
    status: "succeeded",
    created: "2026-12-08T12:00:00Z",
    finished: "2026-12-08T12:05:00Z",
  };
  const { history } = groupJobs([mondayCreatedWednesdayStarted, tuesdayJob]);
  assert.deepEqual(
    history.map((job) => job.id),
    ["job-mon-wed", "job-tue"]
  );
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

test("groupJobs history sorts valid dated rows by epoch time and places invalid timestamps last", () => {
  // Share the same invalid `created` across all three fixtures so the initial created-order
  // pre-sort preserves every input permutation when reaching the history comparator.
  const tzLater: Job = {
    id: "j-tz-1500z",
    op: "inspect",
    status: "succeeded",
    created: "2026-12-09T11:XX:00Z",
    finished: "2026-12-09T10:00:00-05:00",
  };
  const invalidTs: Job = {
    id: "j-invalid",
    op: "inspect",
    status: "cancelled",
    created: "2026-12-09T11:XX:00Z",
  };
  const noonUtc: Job = {
    id: "j-1200z",
    op: "inspect",
    status: "succeeded",
    created: "2026-12-09T11:XX:00Z",
    finished: "2026-12-09T12:00:00Z",
  };

  // Exercise all six permutations to prove comparator transitivity across dated & invalid rows.
  for (const input of [
    [tzLater, invalidTs, noonUtc],
    [tzLater, noonUtc, invalidTs],
    [noonUtc, tzLater, invalidTs],
    [noonUtc, invalidTs, tzLater],
    [invalidTs, tzLater, noonUtc],
    [invalidTs, noonUtc, tzLater],
  ]) {
    const { history } = groupJobs(input);
    assert.deepEqual(
      history.map((job) => job.id),
      ["j-tz-1500z", "j-1200z", "j-invalid"]
    );
  }
});
