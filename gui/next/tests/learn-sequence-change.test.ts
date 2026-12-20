import assert from "node:assert/strict";
import test from "node:test";
import { applyVcfRecord, sequenceChanges, ungapped } from "../src/routes/learn/sequence-change.ts";

for (const [id, changedSequence] of [
  ["snv", "AGT"],
  ["insertion", "ACGT"],
  ["deletion", "AT"],
] as const) {
  test(`sequence change ${id}: alignment and VCF record both turn ACT into ${changedSequence}`, () => {
    const change = sequenceChanges[id];
    assert.equal(change.reference.length, change.changed.length);
    assert.equal(ungapped(change.reference), "ACT");
    assert.equal(ungapped(change.changed), changedSequence);
    assert.equal(applyVcfRecord("ACT", change.vcf), changedSequence);
    assert.ok(!`${change.vcf.reference}${change.vcf.alternate}`.includes("-"));
    for (const row of [change.reference, change.changed]) {
      assert.equal(new Set(row.map((column) => column.key)).size, row.length);
    }
  });
}

test("sequence change VCF record rejects a REF that does not match the reference", () => {
  assert.throws(() => applyVcfRecord("ACT", { position: 2, reference: "T", alternate: "G" }), /does not match/);
});
