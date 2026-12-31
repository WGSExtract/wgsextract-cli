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

test("#3159: pet alignment plans calls as well as aligned reads", () => {
  const { mock } = createMockServer();
  for (const species of ["dog", "cat"]) {
    const reply = mock.handle("POST", "/v1/ops/reads/align", { r1: "/data/pet_R1.fastq.gz", species });
    assert.equal(reply.status, 202);
    assert.ok(reply.body.ui.outputs.some((output) => output.path.endsWith(`_${species}.vcf.gz`)));
  }
});

test("#3159: local reference indexing plans indexes instead of downloads", () => {
  const { mock } = createMockServer();
  const reply = mock.handle("POST", "/v1/ops/ref/index", {
    ref: "/data/ref.fa",
    download: false,
    aligner: "minimap2",
    preset: "map-ont",
  });
  assert.equal(reply.status, 202);
  assert.ok(reply.body.ui.outputs.some((output) => output.path === "/data/ref.fa.map-ont.mmi"));
  assert.ok(reply.body.ui.outputs.every((output) => !output.path.endsWith(".tar")));
  for (const [params, suffix] of [
    [{}, ".bwt"],
    [{ aligner: "bwa-mem2" }, ".bwt.2bit.64"],
    [{ dense_sa: true, interval: 8 }, ".wgse-sa8"],
  ]) {
    const local = mock.handle("POST", "/v1/ops/ref/index", { ref: "/data/ref.fa", download: false, ...params });
    assert.equal(local.status, 202);
    assert.ok(local.body.ui.outputs.some((output) => output.path === `/data/ref.fa${suffix}`));
  }
  const download = mock.handle("POST", "/v1/ops/ref/index", { download: true });
  assert.ok(download.body.ui.outputs.some((output) => output.path.endsWith(".tar")));
});

test("#3159: annotation chain accepts advertised gtex and regulatory tracks", () => {
  const { mock } = createMockServer();
  for (const annotations of ["gtex", "regulatory"]) {
    const reply = mock.handle("POST", "/v1/estimate", {
      op: "annotate/chain",
      params: { input: "/data/sample.vcf.gz", annotations },
    });
    assert.equal(reply.status, 200, JSON.stringify(reply.body));
  }
});

test("#3159: log tail rejects incomplete integer tokens", () => {
  const { mock } = createMockServer();
  const { id } = mock.handle("POST", "/v1/ops/qc/vcf", { input: "/data/sample.vcf.gz" }).body;
  for (const tail of ["2.5", "2junk", "2e3"])
    assert.equal(mock.handle("GET", `/v1/jobs/${id}/log?tail=${tail}`).status, 400);
  assert.equal(mock.handle("GET", `/v1/jobs/${id}/log?tail=2`).status, 200);
});

test("#3159: waiting job returns a reset's missing-job error", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
  const { mock } = createMockServer({ speed: 0 });
  const { id } = mock.handle("POST", "/v1/ops/qc/vcf", { input: "/data/sample.vcf.gz" }).body;
  const pending = globalThis.WGSMMock.request(mock, "GET", `/v1/jobs/${id}?wait=1`);
  mock.handle("POST", "/v1/mock/reset", {});
  t.mock.timers.tick(1000);
  assert.equal((await pending).status, 404);
});

test("#3159: volume paths match directory boundaries", () => {
  createMockServer();
  const system = { id: "system", path: "/" };
  const data = { id: "data", path: "/mnt/data" };
  const machine = { disks: [system, data] };
  for (const path of ["/mnt/database/file", "/mnt/data-other"])
    assert.equal(globalThis.WGSMMock.diskFor(machine, path), system);
  for (const mount of ["/mnt/data", "/mnt/data/"]) {
    data.path = mount;
    for (const path of ["/mnt/data", "/mnt/data/file"]) assert.equal(globalThis.WGSMMock.diskFor(machine, path), data);
  }
});

test("#3159: inherited operation names are unknown operations", () => {
  const { mock } = createMockServer();
  for (const op of ["constructor", "toString"]) {
    const reply = mock.handle("POST", "/v1/estimate", { op, params: {} });
    assert.equal(reply.status, 404);
    assert.equal(reply.body.error.code, "unknown_op");
  }
});

test("#3159: provenance preserves arguments containing spaces and quotes", () => {
  const { mock } = createMockServer();
  const input = '/data/a "quoted" sample.vcf.gz';
  const { id } = mock.handle("POST", "/v1/ops/qc/vcf", { input }).body;
  mock.clock.advance(1_000_000_000);
  const reply = mock.handle("GET", `/v1/jobs/${id}?full=1`);
  assert.deepEqual(reply.body.result.provenance.argv, ["qc", "vcf", "--input", input]);
});

test("#3159: first volume may be named Constructor but duplicates still fail", () => {
  const { mock } = createMockServer();
  const custom = { os: "linux", system: ["Constructor", 100, 200] };
  assert.equal(mock.handle("POST", "/v1/mock/machine", { profile: "custom", custom }).status, 200);
  custom.genomes = ["constructor", 100, "/mnt/data", 200];
  assert.equal(mock.handle("POST", "/v1/mock/machine", { profile: "custom", custom }).status, 400);
});

test("#3159: local default index label and installed flags agree with planned bwa outputs", () => {
  const { mock } = createMockServer();
  const reply = mock.handle("POST", "/v1/ops/ref/index", { ref: "/data/hs38.fa.gz", download: false });
  assert.equal(reply.status, 202);
  const plan = mock.doc().jobs.find((job) => job.id === reply.body.id).plan;
  assert.equal(plan.label, "Build bwa’s index for hs38");
  assert.ok(!plan.flags.includes("mem2-hs38"));
});

test("#3159: pet aligned reads remain library outputs", () => {
  const { mock } = createMockServer();
  for (const species of ["dog", "cat"]) {
    const reply = mock.handle("POST", "/v1/ops/reads/align", { r1: "/data/pet_R1.fastq.gz", species });
    assert.equal(reply.status, 202);
    const plan = mock.doc().jobs.find((job) => job.id === reply.body.id).plan;
    assert.equal(plan.outputs.find((output) => output.kind === "bam").library, true);
  }
});

test("#3159: gtex chain plans its summary or pairs TSV", async (t) => {
  const { mock } = createMockServer();
  for (const annotations of ["gtex", " GTEx "]) {
    for (const pairs of [annotations === "gtex" ? null : "Whole_Blood"]) {
      await t.test(`${annotations} / ${pairs ?? "summary"}`, () => {
        const reply = mock.handle("POST", "/v1/ops/annotate/chain", {
          input: "/data/sample.vcf.gz",
          annotations,
          pairs,
        });
        assert.equal(reply.status, 202);
        const plan = mock.doc().jobs.find((job) => job.id === reply.body.id).plan;
        const output = plan.outputs.find((output) =>
          output.path.endsWith(pairs ? "/chain_gtex_eqtl_pairs.tsv" : "/chain_gtex_eqtl.tsv")
        );
        assert.ok(output, "Expected GTEx associations TSV");
        assert.equal(output.role, "gtex_eqtl_associations");
      });
    }
  }
});
