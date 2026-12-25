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
