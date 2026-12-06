import assert from "node:assert/strict";
import test from "node:test";
import type { Person } from "../src/library.ts";
import {
  actionableDrafts,
  activeDrafts,
  applyImportReceipt,
  buildProposalDrafts,
  dismissedDrafts,
  isDraftReady,
  pendingProposalFiles,
  proposalFileSummary,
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

  // Summary groups kinds cleanly and renders RAW as KIT
  const summary = proposalFileSummary([
    makeFile({ path: "a.bam", name: "a.bam", kind: "BAM", size_bytes: 1_000_000 }),
    makeFile({ path: "a.txt", name: "a.txt", kind: "RAW", size_bytes: 500_000 }),
  ]);
  assert.match(summary, /1 BAM/);
  assert.match(summary, /1 KIT/);
});
