import assert from "node:assert/strict";
import test from "node:test";
import type { Library, Person } from "../src/library.ts";
import {
  actionableDrafts,
  activeDrafts,
  applyImportReceipt,
  buildProposalDrafts,
  dismissedDrafts,
  isDraftReady,
  mergeProposalDrafts,
  pendingProposalFiles,
  proposalFileSummary,
  proposalIdentity,
  reconcileScanResult,
  selectedActionableDrafts,
  type ScanProposalFile,
  type ScanResult,
} from "../src/routes/library/scan-model.ts";

function makeFile(overrides: Partial<ScanProposalFile> & { path: string; name: string }): ScanProposalFile {
  return {
    root: "root-1",
    kind: "VCF",
    size_bytes: 1_500_000,
    file_version: `v-${overrides.path}`,
    in_library: false,
    ...overrides,
  };
}

const existingPeople: Person[] = [
  { id: "p-alice", name: "Alice", files: [] },
  { id: "p-bob", name: "Bob", files: [] },
];

test("#2198: buildProposalDrafts matches existing people and ignores already-in-library or unlisted files", () => {
  const result: ScanResult = {
    root: "root-1",
    path: "",
    folder_name: "family",
    file_count: 5,
    truncated: false,
    proposals: [
      {
        key: "alice",
        kind: "genome",
        name: "Alice",
        folder: "family/Alice",
        existing_person_id: "p-alice",
        files: [
          makeFile({ path: "Alice/a.bam", name: "a.bam", kind: "BAM", in_library: true }),
          makeFile({ path: "Alice/a.vcf", name: "a.vcf", kind: "VCF", in_library: false }),
        ],
      },
      {
        key: "done",
        kind: "genome",
        name: "Done",
        folder: "family/Done",
        files: [
          makeFile({ path: "Done/d.bam", name: "d.bam", kind: "BAM", in_library: true }),
          makeFile({ path: "Done/u.vcf", name: "u.vcf", kind: "VCF", in_library: false, unlisted: true }),
        ],
      },
      {
        key: "carol",
        kind: "microarray",
        name: "Carol Smith",
        folder: "family/Kits",
        existing_person_id: "unknown-id",
        files: [makeFile({ path: "Kits/carol.txt", name: "carol.txt", kind: "RAW", size_bytes: 2_000_000 })],
      },
    ],
  };

  const drafts = buildProposalDrafts(result, existingPeople);
  assert.equal(drafts.length, 3);
  assert.equal(drafts[0].personId, "p-alice");
  assert.equal(drafts[0].selected, true);
  assert.equal(pendingProposalFiles(drafts[0]).length, 1);

  assert.equal(drafts[1].selected, false);
  assert.equal(pendingProposalFiles(drafts[1]).length, 0);

  // Unknown existing_person_id falls back to creating a new person
  assert.equal(drafts[2].personId, "");
  assert.equal(drafts[2].selected, true);
  assert.equal(actionableDrafts(drafts).length, 2);
  assert.equal(selectedActionableDrafts(drafts).length, 2);
});

test("#2198: dismiss, selective import and shared new-person receipt propagation work without a 20-file ceiling", () => {
  const filesForMany = Array.from({ length: 24 }, (_, index) =>
    makeFile({ path: `Cohort/s${index}.vcf`, name: `s${index}.vcf`, kind: "VCF" })
  );
  const result: ScanResult = {
    root: "root-1",
    path: "",
    folder_name: "cohort",
    file_count: 26,
    truncated: false,
    proposals: [
      {
        key: "p1",
        kind: "genome",
        name: "Dana",
        folder: "cohort/Dana",
        files: filesForMany,
      },
      {
        key: "p2",
        kind: "microarray",
        name: "Dana",
        folder: "cohort/Kits",
        files: [makeFile({ path: "Kits/dana.txt", name: "dana.txt", kind: "RAW" })],
      },
      {
        key: "p3",
        kind: "genome",
        name: "Skip Me",
        folder: "cohort/Skip",
        files: [makeFile({ path: "Skip/x.fastq.gz", name: "x.fastq.gz", kind: "FASTQ" })],
      },
    ],
  };

  const drafts = buildProposalDrafts(result, existingPeople);
  // Dismiss the third proposal
  drafts[2].dismissed = true;
  drafts[2].selected = false;
  assert.equal(activeDrafts(drafts).length, 2);
  assert.equal(dismissedDrafts(drafts).length, 1);
  assert.equal(pendingProposalFiles(drafts[0]).length, 24);

  // Blank name is not ready; valid name is ready
  drafts[0].name = "   ";
  assert.equal(isDraftReady(drafts[0], existingPeople), false);
  drafts[0].name = "Dana";
  assert.equal(isDraftReady(drafts[0], existingPeople), true);

  // Importing the first file of a new person propagates person_id to same-name proposals
  applyImportReceipt(drafts, drafts[0], filesForMany[0], {
    person_id: "p-dana-new",
    file_id: "f-0",
    version: "v2",
  });
  assert.equal(drafts[0].personId, "p-dana-new");
  assert.equal(drafts[1].personId, "p-dana-new");
  assert.equal(pendingProposalFiles(drafts[0]).length, 23);

  // Summary groups kinds cleanly and renders RAW as MICROARRAY
  const summary = proposalFileSummary([
    makeFile({ path: "a.bam", name: "a.bam", kind: "BAM", size_bytes: 1_000_000 }),
    makeFile({ path: "a.txt", name: "a.txt", kind: "RAW", size_bytes: 500_000 }),
  ]);
  assert.match(summary, /1 BAM/);
  assert.match(summary, /1 MICROARRAY/);
});

test("#2198: reconcileScanResult and mergeProposalDrafts update ownership, in_library and unlisted after library_changed", () => {
  const initial: ScanResult = {
    root: "root-1",
    path: "",
    folder_name: "family",
    file_count: 4,
    truncated: false,
    proposals: [
      {
        key: "alice",
        kind: "genome",
        name: "Alice",
        folder: "family/Alice",
        files: [
          makeFile({ path: "Alice/a.bam", name: "a.bam", kind: "BAM" }),
          makeFile({ path: "Alice/a.vcf", name: "a.vcf", kind: "VCF" }),
        ],
      },
      {
        key: "bob",
        kind: "genome",
        name: "Bob",
        folder: "family/Bob",
        existing_person_id: "p-bob",
        files: [makeFile({ path: "Bob/b.vcf", name: "b.vcf", kind: "VCF" })],
      },
      {
        key: "carol",
        kind: "microarray",
        name: "Carol",
        folder: "family/Kits",
        files: [makeFile({ path: "Kits/carol.txt", name: "carol.txt", kind: "RAW" })],
      },
    ],
  };

  const drafts = buildProposalDrafts(initial, existingPeople);
  // User dismissed Carol before another session edited the library
  drafts[2].dismissed = true;
  drafts[2].selected = false;

  // Another session registered Alice/a.bam to Charlie, unlisted Bob/b.vcf, and removed Bob
  const updatedLibrary: Library = {
    version: "v-after",
    people: [
      {
        id: "p-charlie",
        name: "Charlie",
        files: [
          {
            id: "f-a-bam",
            name: "a.bam",
            tag: "BAM",
            size_gb: 0.001,
            status: "ready",
            selection: { root: "root-1", path: "Alice/a.bam", file_version: "v-Alice/a.bam" },
          },
        ],
      },
    ],
    unassigned: [],
    unlisted: [
      {
        id: "f-b-vcf",
        name: "b.vcf",
        tag: "VCF",
        size_gb: 0.001,
        status: "ready",
        selection: { root: "root-1", path: "Bob/b.vcf", file_version: "v-Bob/b.vcf" },
      },
    ],
  };

  const reconciled = reconcileScanResult(initial, updatedLibrary);
  const merged = mergeProposalDrafts(drafts, reconciled, updatedLibrary.people);

  // Alice/a.bam is now marked in_library under Charlie; only a.vcf stays pending and attaches to Charlie
  assert.equal(merged[0].proposal.files[0].in_library, true);
  assert.equal(merged[0].proposal.files[0].existing_person_id, "p-charlie");
  assert.deepEqual(
    pendingProposalFiles(merged[0]).map((file) => file.name),
    ["a.vcf"]
  );
  assert.equal(merged[0].personId, "p-charlie");
  assert.equal(merged[0].selected, true);

  // Bob/b.vcf is now unlisted and Bob was removed, so Bob is no longer actionable
  assert.equal(merged[1].proposal.files[0].unlisted, true);
  assert.equal(pendingProposalFiles(merged[1]).length, 0);
  assert.equal(merged[1].personId, "");
  assert.equal(merged[1].selected, false);

  // Carol stays dismissed
  assert.equal(merged[2].dismissed, true);
  assert.equal(merged[2].selected, false);
  assert.equal(actionableDrafts(merged).length, 1);

  // If Alice/a.vcf is also registered externally, no actionable drafts remain
  updatedLibrary.people[0].files.push({
    id: "f-a-vcf",
    name: "a.vcf",
    tag: "VCF",
    size_gb: 0.001,
    status: "ready",
    selection: { root: "root-1", path: "Alice/a.vcf", file_version: "v-Alice/a.vcf" },
  });
  const fullyRegistered = mergeProposalDrafts(
    merged,
    reconcileScanResult(reconciled, updatedLibrary),
    updatedLibrary.people
  );
  assert.equal(pendingProposalFiles(fullyRegistered[0]).length, 0);
  assert.equal(fullyRegistered[0].selected, false);
  assert.equal(actionableDrafts(fullyRegistered).length, 0);
});

test("#2198: mergeProposalDrafts matches by stable file identity when collision-suffixed keys shift on rescan", () => {
  const initial: ScanResult = {
    root: "root-1",
    path: "",
    folder_name: "intake",
    file_count: 2,
    truncated: false,
    proposals: [
      {
        key: "sample",
        kind: "genome",
        name: "sample",
        folder: "intake/A/sample",
        files: [makeFile({ path: "A/sample/a.bam", name: "a.bam", kind: "BAM" })],
      },
      {
        key: "sample#2",
        kind: "genome",
        name: "sample",
        folder: "intake/B/sample",
        files: [makeFile({ path: "B/sample/b.bam", name: "b.bam", kind: "BAM" })],
      },
    ],
  };

  const drafts = buildProposalDrafts(initial, existingPeople);
  // User edits and dismisses the first proposal, and assigns the second proposal to Bob
  drafts[0].personId = "p-alice";
  drafts[0].name = "Alice Custom";
  drafts[0].dismissed = true;
  drafts[0].selected = false;

  drafts[1].personId = "p-bob";
  drafts[1].name = "Bob Custom";
  drafts[1].dismissed = false;
  drafts[1].selected = true;

  // On rescan, A/sample was deleted so B/sample shifts from key "sample#2" to "sample",
  // and an unrelated C/sample appears at "sample#2".
  const rescanned: ScanResult = {
    root: "root-1",
    path: "",
    folder_name: "intake",
    file_count: 2,
    truncated: false,
    proposals: [
      {
        key: "sample",
        kind: "genome",
        name: "sample",
        folder: "intake/B/sample",
        files: [makeFile({ path: "B/sample/b.bam", name: "b.bam", kind: "BAM" })],
      },
      {
        key: "sample#2",
        kind: "genome",
        name: "sample",
        folder: "intake/C/sample",
        files: [makeFile({ path: "C/sample/c.bam", name: "c.bam", kind: "BAM" })],
      },
    ],
  };

  // Stable identity stays invariant across key shifts
  assert.equal(proposalIdentity(initial.proposals[1]), proposalIdentity(rescanned.proposals[0]));
  assert.notEqual(proposalIdentity(initial.proposals[0]), proposalIdentity(rescanned.proposals[0]));

  const merged = mergeProposalDrafts(drafts, rescanned, existingPeople);
  assert.equal(merged.length, 2);

  // B/sample keeps its own destination, edited name, and active state instead of inheriting A/sample's
  assert.equal(merged[0].proposal.folder, "intake/B/sample");
  assert.equal(merged[0].personId, "p-bob");
  assert.equal(merged[0].name, "Bob Custom");
  assert.equal(merged[0].dismissed, false);
  assert.equal(merged[0].selected, true);

  // Brand-new C/sample does not inherit B/sample's state even though it took key "sample#2"
  assert.equal(merged[1].proposal.folder, "intake/C/sample");
  assert.equal(merged[1].personId, "");
  assert.equal(merged[1].name, "sample");
  assert.equal(merged[1].dismissed, false);
  assert.equal(merged[1].selected, true);
});

test("#2198: an explicit New person choice survives a refresh even when the proposal matched an existing person", () => {
  const result: ScanResult = {
    root: "root-1",
    path: "",
    folder_name: "family",
    file_count: 1,
    truncated: false,
    proposals: [
      {
        key: "bob",
        kind: "genome",
        name: "Bob",
        folder: "family/Bob",
        existing_person_id: "p-bob",
        files: [makeFile({ path: "Bob/b.vcf", name: "b.vcf", kind: "VCF" })],
      },
    ],
  };
  const drafts = buildProposalDrafts(result, existingPeople);
  assert.equal(drafts[0].personId, "p-bob");
  drafts[0].personId = "";
  drafts[0].name = "Bobby";
  const merged = mergeProposalDrafts(drafts, result, existingPeople);
  assert.equal(merged[0].personId, "");
  assert.equal(merged[0].name, "Bobby");
});

test("#2198: identical default proposal names are not merged into one person on import", () => {
  const result: ScanResult = {
    root: "root-1",
    path: "",
    folder_name: "family",
    file_count: 2,
    truncated: false,
    proposals: [
      {
        key: "reads_R1",
        kind: "genome",
        name: "reads_R1",
        folder: "family/Alice/sample",
        files: [makeFile({ path: "Alice/sample/reads_R1.fastq", name: "reads_R1.fastq", kind: "FASTQ" })],
      },
      {
        key: "reads_R1-2",
        kind: "genome",
        name: "reads_R1",
        folder: "family/Bob/sample",
        files: [makeFile({ path: "Bob/sample/reads_R1.fastq", name: "reads_R1.fastq", kind: "FASTQ" })],
      },
    ],
  };
  const drafts = buildProposalDrafts(result, existingPeople);
  applyImportReceipt(drafts, drafts[0], drafts[0].proposal.files[0], {
    person_id: "p-new",
  } as Parameters<typeof applyImportReceipt>[3]);
  assert.equal(drafts[0].personId, "p-new");
  assert.equal(drafts[1].personId, "");

  // A deliberate shared name still merges.
  const renamed = buildProposalDrafts(result, existingPeople);
  renamed[0].name = "Carol";
  renamed[1].name = "Carol";
  applyImportReceipt(renamed, renamed[0], renamed[0].proposal.files[0], {
    person_id: "p-carol",
  } as Parameters<typeof applyImportReceipt>[3]);
  assert.equal(renamed[1].personId, "p-carol");
});

test("#2253: online-only scan files without file_version are not importable", () => {
  const result: ScanResult = {
    root: "root-1",
    path: "",
    folder_name: "family",
    file_count: 3,
    truncated: false,
    proposals: [
      {
        key: "alice",
        kind: "genome",
        name: "Alice",
        folder: "family/Alice",
        files: [
          makeFile({ path: "Alice/local.vcf", name: "local.vcf", kind: "VCF" }),
          makeFile({
            path: "Alice/cloud.bam",
            name: "cloud.bam",
            kind: "BAM",
            file_version: undefined,
            online_only: true,
          }),
        ],
      },
      {
        key: "carol",
        kind: "microarray",
        name: "Carol",
        folder: "family/Kits",
        files: [
          makeFile({
            path: "Kits/carol.txt",
            name: "carol.txt",
            kind: "unknown",
            file_version: undefined,
            online_only: true,
          }),
        ],
      },
    ],
  };
  const drafts = buildProposalDrafts(result, existingPeople);
  assert.deepEqual(
    pendingProposalFiles(drafts[0]).map((file) => file.name),
    ["local.vcf"]
  );
  assert.equal(drafts[0].selected, true);
  assert.deepEqual(pendingProposalFiles(drafts[1]), []);
  assert.equal(drafts[1].selected, false);
});
