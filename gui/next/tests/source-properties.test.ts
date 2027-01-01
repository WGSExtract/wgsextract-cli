import assert from "node:assert/strict";
import test from "node:test";
import type { GenomeFile, Library, Person } from "../src/library.ts";
import type { Draft, InputSchema } from "../src/tools/schema.ts";
import {
  applyInferredProperties,
  hasIncompatibleT2tVersion,
  hasUnsupportedBuild,
  inferBuildFromFilename,
  inferFileBuild,
  inferredToolProperties,
  matchBuildChoice,
  matchSexChoice,
  normalizeBuild,
} from "../src/tools/source-properties.ts";

const pgsSchema: InputSchema = {
  properties: {
    input: { type: "string", format: "path" },
    build: { type: "string", enum: ["GRCh37", "GRCh38"] },
    trait: { type: "string" },
  },
  required: ["input", "build"],
};

const byronVcf: GenomeFile = {
  id: "byron-vcf",
  name: "byron.vcf.gz",
  path: "/data/byron.vcf.gz",
  tag: "VCF",
  build: "hg38",
  sex: "male",
  size_gb: 1.5,
  status: "ready",
};

const kenVcf: GenomeFile = {
  id: "ken-vcf",
  name: "ken_calls.vcf.gz",
  path: "/data/ken_calls.vcf.gz",
  tag: "VCF",
  build: "GRCh37",
  sex: "male",
  size_gb: 1.2,
  status: "ready",
};

const t2tVcf: GenomeFile = {
  id: "t2t-vcf",
  name: "chm13.vcf.gz",
  path: "/data/chm13.vcf.gz",
  tag: "VCF",
  build: "T2T CHM13",
  size_gb: 1.1,
  status: "ready",
};

const unknownVcf: GenomeFile = {
  id: "unknown-vcf",
  name: "sample.vcf.gz",
  path: "/data/sample.vcf.gz",
  tag: "VCF",
  size_gb: 0.8,
  status: "ready",
};

const library: Pick<Library, "people" | "unassigned"> = {
  people: [
    { id: "byron", name: "Byron", files: [byronVcf] },
    { id: "ken", name: "Ken McDonald", files: [kenVcf] },
  ] satisfies Person[],
  unassigned: [t2tVcf, unknownVcf],
};

test("normalizes build aliases and rejects ambiguous names", () => {
  assert.equal(normalizeBuild("GRCh38"), "grch38");
  assert.equal(normalizeBuild("hg38"), "grch38");
  assert.equal(normalizeBuild("hs38DH"), "grch38");
  assert.equal(normalizeBuild("GRCh38.p14"), "grch38");
  assert.equal(normalizeBuild("GRCh37"), "grch37");
  assert.equal(normalizeBuild("GRCh37 / hg19"), "grch37");
  assert.equal(normalizeBuild("hg19"), "grch37");
  assert.equal(normalizeBuild("b37"), "grch37");
  assert.equal(normalizeBuild("T2T-CHM13v2.0"), "t2t");
  assert.equal(normalizeBuild("CHM13v2.0"), "t2t");
  assert.equal(normalizeBuild("T2Tv20"), "t2t");
  assert.equal(normalizeBuild("hg18"), undefined);
  assert.equal(normalizeBuild("NCBI36"), undefined);
  assert.equal(normalizeBuild("hg19_to_hg38"), undefined);
});

test("infers build from clear filename tokens without guessing on bare numbers or liftover names", () => {
  assert.equal(inferBuildFromFilename("/data/byron_GRCh38.vcf.gz"), "grch38");
  assert.equal(inferBuildFromFilename("/data/sample.hg19.bam"), "grch37");
  assert.equal(inferBuildFromFilename("/data/demo-chm13v2.0.cram"), "t2t");
  assert.equal(inferBuildFromFilename("/data/sample38.vcf.gz"), undefined);
  assert.equal(inferBuildFromFilename("/data/hg19_to_hg38_liftover.vcf.gz"), undefined);
});

test("health/pgs auto-selects GRCh38 from Byron's VCF, updates to GRCh37 on file switch, and clears on unsupported/unknown builds", () => {
  const drafts: Record<string, Draft> = {};
  const errors: Record<string, string> = { build: "Enter reference build." };
  const autoFilled = new Set<string>();
  const manualFields = new Set<string>();

  // 1. Select Byron's GRCh38 (hg38) VCF on /next/task/pgs
  const inferredByron = inferredToolProperties({
    op: "health/pgs",
    schema: pgsSchema,
    library,
    path: byronVcf.path,
  });
  assert.deepEqual(inferredByron, { build: "GRCh38" });
  applyInferredProperties({ inferred: inferredByron, drafts, errors, autoFilled, manualFields });
  assert.equal(drafts.build, "GRCh38");
  assert.equal(errors.build, undefined);

  // 2. Switch to Ken's GRCh37 VCF -> previously auto-filled build updates cleanly
  const inferredKen = inferredToolProperties({
    op: "health/pgs",
    schema: pgsSchema,
    library,
    path: kenVcf.path,
  });
  assert.deepEqual(inferredKen, { build: "GRCh37" });
  applyInferredProperties({ inferred: inferredKen, drafts, errors, autoFilled, manualFields });
  assert.equal(drafts.build, "GRCh37");

  // 3. Switch to T2T VCF (not in health/pgs choices) -> clears stale auto-filled build
  const inferredT2t = inferredToolProperties({
    op: "health/pgs",
    schema: pgsSchema,
    library,
    path: t2tVcf.path,
  });
  assert.deepEqual(inferredT2t, {});
  applyInferredProperties({ inferred: inferredT2t, drafts, errors, autoFilled, manualFields });
  assert.equal(drafts.build, "");
  assert.equal(autoFilled.has("build"), false);
});

test("manual override of build is preserved when another field or source file changes", () => {
  const drafts: Record<string, Draft> = {};
  const errors: Record<string, string> = {};
  const autoFilled = new Set<string>();
  const manualFields = new Set<string>();

  // Auto-select GRCh38 for Byron
  applyInferredProperties({
    inferred: inferredToolProperties({ op: "health/pgs", schema: pgsSchema, library, path: byronVcf.path }),
    drafts,
    errors,
    autoFilled,
    manualFields,
  });
  assert.equal(drafts.build, "GRCh38");

  // User manually overrides build to GRCh37
  drafts.build = "GRCh37";
  manualFields.add("build");
  autoFilled.delete("build");

  // User changes another field (trait) or switches back to a GRCh38 file -> manual override stays intact
  drafts.trait = "height";
  applyInferredProperties({
    inferred: inferredToolProperties({ op: "health/pgs", schema: pgsSchema, library, path: byronVcf.path }),
    drafts,
    errors,
    autoFilled,
    manualFields,
  });
  assert.equal(drafts.build, "GRCh37");
});

test("auto-selects build and sex across varied tool schemas and skips metadata-setter and reference ops", () => {
  const geneSchema: InputSchema = {
    properties: {
      input: { type: "string", format: "path" },
      build: { type: "string", enum: ["hg38", "hg19", "t2t"] },
    },
  };
  assert.deepEqual(inferredToolProperties({ op: "lookup/gene", schema: geneSchema, library, path: byronVcf.path }), {
    build: "hg38",
  });

  const vepSchema: InputSchema = {
    properties: {
      input: { type: "string", format: "path" },
      vep_assembly: { type: "string", enum: ["GRCh37", "GRCh38", "T2T-CHM13v2.0"] },
    },
  };
  assert.deepEqual(inferredToolProperties({ op: "annotate/vep", schema: vepSchema, library, path: t2tVcf.path }), {
    vep_assembly: "T2T-CHM13v2.0",
  });

  const repeatsSchema: InputSchema = {
    properties: {
      input: { type: "string", format: "path" },
      sex: { type: "string", enum: ["male", "female"] },
    },
  };
  assert.deepEqual(
    inferredToolProperties({ op: "health/repeats", schema: repeatsSchema, library, path: byronVcf.path }),
    { sex: "male" }
  );

  // Non-library file path falls back to filename build token
  assert.deepEqual(
    inferredToolProperties({ op: "health/pgs", schema: pgsSchema, library, path: "/external/dad_hg38.vcf.gz" }),
    { build: "GRCh38" }
  );

  // library/facts/set and ref/* are intentionally skipped
  assert.deepEqual(
    inferredToolProperties({ op: "library/facts/set", schema: repeatsSchema, library, path: byronVcf.path }),
    {}
  );
  assert.deepEqual(inferredToolProperties({ op: "data/get", schema: geneSchema, library, path: byronVcf.path }), {});
});

test("matchBuildChoice and matchSexChoice require unambiguous single matches", () => {
  assert.equal(matchBuildChoice("grch38", ["hg38", "GRCh38"]), undefined);
  assert.equal(matchBuildChoice("grch38", ["GRCh37", "GRCh38"]), "GRCh38");
  assert.equal(matchSexChoice("female", ["U", "M", "F"]), "F");
  assert.equal(inferFileBuild({ name: "plain.vcf", ref: "hs38DH" }), "grch38");
});

test("rejects explicitly older T2T/CHM13 drafts so they never auto-select CHM13v2.0", () => {
  for (const draft of [
    "T2T CHM13 v1.1 Draft",
    "CHM13v1.1",
    "CHM13 v1.0",
    "T2T-CHM13v1.0",
    "T2T v0.9",
    "T2Tv09",
    "T2Tv10",
    "T2Tv11",
    "t2tv11",
    "T2T CHM13 Draft",
  ]) {
    assert.equal(hasIncompatibleT2tVersion(draft), true, `Expected ${draft} to be rejected`);
    assert.equal(normalizeBuild(draft), undefined, `Expected normalizeBuild(${draft}) to be undefined`);
  }

  const lookupSchema: InputSchema = {
    properties: {
      input: { type: "string", format: "path" },
      build: { type: "string", enum: ["GRCh37", "GRCh38", "CHM13v2.0"] },
    },
  };

  // Explicit older draft build label returns no match for CHM13v2.0
  assert.deepEqual(
    inferredToolProperties({
      op: "lookup/variant",
      schema: lookupSchema,
      file: {
        id: "draft-11",
        name: "draft.vcf.gz",
        path: "/data/draft.vcf.gz",
        tag: "VCF",
        build: "T2T CHM13 v1.1 Draft",
        size_gb: 1,
        status: "ready",
      },
    }),
    {}
  );

  // Generic T2T build with an older explicit ref metadata (including compact codes like T2Tv09) is also rejected
  for (const ref of ["chm13v1.1", "T2Tv09", "T2Tv10", "T2Tv11"]) {
    assert.deepEqual(
      inferredToolProperties({
        op: "lookup/variant",
        schema: lookupSchema,
        file: {
          id: `draft-ref-${ref}`,
          name: "draft_ref.vcf.gz",
          path: "/data/draft_ref.vcf.gz",
          tag: "VCF",
          build: "T2T CHM13",
          ref,
          size_gb: 1,
          status: "ready",
        },
      }),
      {},
      `Expected ref ${ref} + build T2T CHM13 not to map to CHM13v2.0`
    );
  }

  // Filename with an older T2T draft version is rejected
  assert.equal(inferBuildFromFilename("/data/sample_chm13_v1.1_calls.vcf.gz"), undefined);
  assert.equal(inferBuildFromFilename("/data/sample_t2t_v0.9.vcf.gz"), undefined);

  // Valid v2.0 labels and generic T2T without older ref still match CHM13v2.0 cleanly
  assert.deepEqual(
    inferredToolProperties({
      op: "lookup/variant",
      schema: lookupSchema,
      file: {
        id: "v20",
        name: "v20.vcf.gz",
        path: "/data/v20.vcf.gz",
        tag: "VCF",
        build: "T2T CHM13",
        ref: "T2Tv20",
        size_gb: 1,
        status: "ready",
      },
    }),
    { build: "CHM13v2.0" }
  );
});

test("explicit Build 36 (hg18 / NCBI36) metadata is treated as known-unsupported without falling through to filename guessing", () => {
  for (const label of ["hg18", "hg18h", "NCBI36", "NCBI 36", "Build 36", "build 36", "b36", "36"]) {
    assert.equal(hasUnsupportedBuild(label), true, `Expected hasUnsupportedBuild(${label}) to be true`);
    assert.equal(normalizeBuild(label), undefined);
  }
  assert.equal(hasUnsupportedBuild("hg19"), false);
  assert.equal(hasUnsupportedBuild("GRCh38"), false);

  const misleadingHg18Bam: GenomeFile = {
    id: "legacy-hg18-bam",
    name: "sample.hg38.bam",
    path: "/data/sample.hg38.bam",
    tag: "BAM",
    build: "hg18",
    size_gb: 20,
    status: "ready",
  };
  assert.equal(inferFileBuild(misleadingHg18Bam, misleadingHg18Bam.path), undefined);
  assert.deepEqual(
    inferredToolProperties({
      op: "health/pgs",
      schema: pgsSchema,
      file: misleadingHg18Bam,
      path: misleadingHg18Bam.path,
    }),
    {}
  );

  for (const build of ["NCBI36", "Build 36", "build 36"]) {
    const file: GenomeFile = {
      id: `legacy-${build}`,
      name: "sample.GRCh38.vcf.gz",
      path: "/data/sample.GRCh38.vcf.gz",
      tag: "VCF",
      build,
      size_gb: 1,
      status: "ready",
    };
    assert.equal(inferFileBuild(file, file.path), undefined, `build=${build} must not guess GRCh38 from filename`);
    assert.deepEqual(
      inferredToolProperties({
        op: "health/pgs",
        schema: pgsSchema,
        file,
        path: file.path,
      }),
      {},
      `inferredToolProperties(build=${build}) must not auto-fill GRCh38`
    );
  }

  const refHg18File: GenomeFile = {
    id: "legacy-ref-hg18",
    name: "sample.hg19.bam",
    path: "/data/sample.hg19.bam",
    tag: "BAM",
    ref: "hg18.fa.gz",
    size_gb: 15,
    status: "ready",
  };
  assert.equal(inferFileBuild(refHg18File, refHg18File.path), undefined);
  assert.deepEqual(
    inferredToolProperties({
      op: "health/pgs",
      schema: pgsSchema,
      file: refHg18File,
      path: refHg18File.path,
    }),
    {}
  );

  // Path-valued reference metadata inspects basename first so a parent folder like
  // /refs/grch38/ cannot mask hg18.fa.gz or trick normalizeBuild into returning grch38.
  for (const refPath of [
    "/refs/grch38/hg18.fa.gz",
    "C:\\refs\\GRCh38\\hg18.fa.gz",
    "file:///refs/GRCh38/hg18.fa.gz",
    "file:///refs/hg18.fa.gz#GRCh38",
    "file:///refs/hg18.fa.gz?build=GRCh38",
    "refs/hg38/hg18.fa.gz",
    "refs/GRCh38/hg18 reference.fa.gz",
  ]) {
    assert.equal(hasUnsupportedBuild(refPath), true, `Expected hasUnsupportedBuild(${refPath}) to be true`);
    assert.equal(normalizeBuild(refPath), undefined, `Expected normalizeBuild(${refPath}) to be undefined`);
    const file: GenomeFile = {
      id: `path-ref-${refPath}`,
      name: "sample.GRCh38.bam",
      path: "/data/sample.GRCh38.bam",
      tag: "BAM",
      ref: refPath,
      size_gb: 20,
      status: "ready",
    };
    assert.equal(inferFileBuild(file, file.path), undefined, `ref=${refPath} must not infer grch38`);
    assert.deepEqual(
      inferredToolProperties({
        op: "health/pgs",
        schema: pgsSchema,
        file,
        path: file.path,
      }),
      {},
      `inferredToolProperties(ref=${refPath}) must not auto-fill GRCh38`
    );
  }

  // Conversely, a valid GRCh38 FASTA stored under an hg18 parent folder still resolves to grch38.
  assert.equal(hasUnsupportedBuild("/refs/hg18/GRCh38.fa.gz"), false);
  assert.equal(normalizeBuild("/refs/hg18/GRCh38.fa.gz"), "grch38");
});

test("#3277: display-only Windows aliases do not change build or sex inference or manual values", () => {
  const path = "D:\\Run A\\sample.hg38.bam";
  const alias = "D:/Run A/sample.hg38.bam";
  const file: GenomeFile = { ...byronVcf, path, name: "sample.hg38.bam", tag: "BAM", build: "hg18", sex: "female" };
  const library = { people: [], unassigned: [file] };
  const schema: InputSchema = {
    properties: {
      build: { type: "string", enum: ["GRCh37", "GRCh38"] },
      sex: { type: "string", enum: ["male", "female"] },
    },
  };
  const infer = (input: string) => inferredToolProperties({ op: "health/pgs", schema, library, path: input });
  assert.deepEqual(infer(path), { sex: "female" });
  assert.deepEqual(infer(alias), { build: "GRCh38" });
  file.build = "hg19";
  assert.deepEqual(infer(path), { build: "GRCh37", sex: "female" });
  assert.deepEqual(infer(alias), { build: "GRCh38" });
  const drafts = { build: "GRCh37", sex: "male", input: alias };
  assert.deepEqual(
    applyInferredProperties({
      inferred: infer(alias),
      drafts,
      errors: {},
      autoFilled: new Set(),
      manualFields: new Set(["build", "sex"]),
    }),
    []
  );
  assert.deepEqual(drafts, { build: "GRCh37", sex: "male", input: alias });
});
