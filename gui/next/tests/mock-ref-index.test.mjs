import assert from "node:assert/strict";
import test from "node:test";
import { createMockServer } from "../dev-mock/mock-server/server.mjs";

test("#3036: the dev mock enforces the minimap2 preset and dense suffix-array rules", () => {
  const { mock } = createMockServer();
  const op = "ref/index";
  for (const [params, message] of [
    [{ dense_sa: true, preset: "map-ont" }, "--preset only applies with --aligner minimap2."],
    [{ aligner: "bwa-mem2", preset: "map-ont" }, "--preset only applies with --aligner minimap2."],
    [{ aligner: "minimap2" }, "--aligner minimap2 requires --preset."],
    [{ dense_sa: true, aligner: "minimap2", preset: "map-ont" }, "--dense-sa only applies with --aligner bwa."],
  ]) {
    for (const result of [
      mock.handle("POST", "/v1/estimate", { op, params }),
      mock.handle("POST", `/v1/ops/${op}`, params),
    ]) {
      assert.equal(result.status, 400);
      assert.deepEqual(result.body.error, { code: "usage", message });
    }
  }
  for (const params of [{ dense_sa: true }, { aligner: "minimap2", preset: "map-ont" }]) {
    assert.equal(mock.handle("POST", "/v1/estimate", { op, params }).status, 200);
  }
});

test("#3159: submission blocks a job that needs more RAM than the mock has", () => {
  const { mock } = createMockServer();
  const op = "qc/vcf";
  const params = (memGB) => ({ input: "/data/sample.vcf.gz", _mock: { memGB } });
  const { ram_gb: ram } = mock.handle("POST", "/v1/estimate", { op, params: params(1) }).body;
  assert.equal(mock.handle("POST", "/v1/estimate", { op, params: params(ram + 1) }).body.fits_memory, false);
  const blocked = mock.handle("POST", `/v1/ops/${op}`, params(ram + 1));
  assert.equal(blocked.status, 409);
  assert.equal(blocked.body.error.code, "insufficient_memory");
  assert.equal(mock.handle("POST", `/v1/ops/${op}`, params(ram)).status, 202);
});

test("#3159: adding a generated file to a seed person succeeds", () => {
  const { mock } = createMockServer();
  const added = mock.handle("POST", "/v1/mock/files", { whose: "reginald", template: "nebula-30x" });
  assert.equal(added.status, 200);
  assert.equal(added.body.files.length, 1);
  assert.deepEqual(
    added.body.people.map(({ id, generated }) => ({ id, generated })),
    [{ id: "reginald", generated: false }]
  );
});
