import assert from "node:assert/strict";
import test from "node:test";
import {
  clair3ModelPolicyId,
  licenseTermsUrl,
  resourceLicense,
  toolLicensesPolicy,
  useTypesPolicy,
} from "../../app/shared/policy.ts";
import { buildDataRows, dataRowPolicyId } from "../src/references/data-rows.ts";
import type { Inventory } from "../src/references/api.ts";
import {
  activeUseType,
  allOperationsDisallowed,
  disallowedForChoice,
  disallowedForDrafts,
  disallowedForOperation,
  disallowedUse,
  distinctLicenseName,
  effectiveToolDrafts,
  parseSettingsUseType,
  resolveUseTypeState,
} from "../src/use-type.ts";

test("activeUseType defaults to central policy default and normalizes valid inputs", () => {
  assert.equal(activeUseType(undefined), useTypesPolicy().default_use_type);
  assert.equal(activeUseType(""), "personal");
  assert.equal(activeUseType("ACADEMIC"), "academic");
  assert.equal(activeUseType(" commercial "), "commercial");
  assert.equal(activeUseType("enterprise"), "personal");
});

test("resolveUseTypeState distinguishes loading, error, failed refresh, blank/invalid value, and absent default", () => {
  assert.deepEqual(resolveUseTypeState({ installed: false }), { status: "ready", useType: "personal" });
  assert.deepEqual(resolveUseTypeState({ installed: true, settings: undefined, settingsError: false }), {
    status: "loading",
  });
  assert.deepEqual(resolveUseTypeState({ installed: true, settings: undefined, settingsError: true }), {
    status: "error",
  });
  // A failed or in-flight refresh after a prior successful read must NOT reuse cached personal state.
  assert.deepEqual(
    resolveUseTypeState({
      installed: true,
      settings: { values: { keep_awake: false, use_type: "personal" } },
      settingsStatus: "error",
    }),
    { status: "error" }
  );
  assert.deepEqual(
    resolveUseTypeState({
      installed: true,
      settings: { values: { keep_awake: false, use_type: "personal" } },
      settingsStatus: "loading",
    }),
    { status: "loading" }
  );
  // Absent key defaults to personal; explicitly present blank/whitespace or unknown values fail closed.
  assert.equal(parseSettingsUseType(undefined), "personal");
  assert.equal(parseSettingsUseType(null), "personal");
  assert.equal(parseSettingsUseType(""), undefined);
  assert.equal(parseSettingsUseType("   "), undefined);
  assert.equal(parseSettingsUseType("bogus"), undefined);
  assert.equal(parseSettingsUseType(42), undefined);

  assert.deepEqual(
    resolveUseTypeState({ installed: true, settings: { values: { keep_awake: false } }, settingsStatus: "ready" }),
    { status: "ready", useType: "personal" }
  );
  assert.deepEqual(
    resolveUseTypeState({
      installed: true,
      settings: { values: { keep_awake: false, use_type: "commercial" } },
      settingsStatus: "ready",
    }),
    { status: "ready", useType: "commercial" }
  );
  for (const bad of ["", "   ", "enterprise", 42]) {
    assert.deepEqual(
      resolveUseTypeState({
        installed: true,
        settings: { values: { keep_awake: false, use_type: bad as never } },
        settingsStatus: "ready",
      }),
      { status: "error" }
    );
  }

  // Pending and failed settings fail closed ONLY for use-type-gated items, never unrestricted items.
  assert.equal(disallowedUse("cadd", { status: "loading" })?.status, "loading");
  assert.equal(disallowedUse("gene_iobio", { status: "error" })?.status, "error");
  assert.equal(disallowedUse("clinvar", { status: "loading" }), undefined);
  assert.equal(disallowedUse("clinvar", { status: "error" }), undefined);
  assert.equal(disallowedUse("bootstrap", { status: "loading" }), undefined);
});

test("disallowedUse blocks only policy-disallowed items and localizes resource and feature summaries", () => {
  const commercialBlocked = [
    "cadd",
    "revel",
    "spliceai",
    "pharmgkb",
    "mitotree-rcrs",
    "ucsc-liftover-chains",
    "benchmark-ont-hg002",
    "clair3-models-rerio",
    "dorado",
    "cyrius",
    "gene_iobio",
    "PGS000027",
  ];
  for (const id of commercialBlocked) {
    const info = disallowedUse(id, "commercial", "en");
    assert.ok(info, `expected ${id} to be disallowed under commercial`);
    assert.equal(info.status, "disallowed");
    assert.equal(info.useType, "commercial");
    assert.ok(info.summary.length > 0, `expected non-empty summary for ${id}`);
    assert.ok(info.licenseUrl.startsWith("http"), `expected licence URL for ${id}`);
    assert.ok(licenseTermsUrl(info.licenseUrl), `expected ${info.licenseUrl} to be allowlisted by licenseTermsUrl`);
  }

  assert.equal(licenseTermsUrl("https://evil.example/license"), undefined);

  const caddCommercial = disallowedUse("cadd", "commercial", "en");
  assert.equal(caddCommercial?.licenseName, resourceLicense("cadd")?.license);
  assert.equal(caddCommercial?.licenseUrl, resourceLicense("cadd")?.license_url);

  const caddGerman = disallowedUse("cadd", "commercial", "de");
  assert.ok(caddGerman?.summary.includes("kommerziell"));

  const doradoCommercial = disallowedUse("dorado", "commercial", "en");
  assert.equal(doradoCommercial?.licenseName, toolLicensesPolicy().dorado.name);
  assert.equal(doradoCommercial?.licenseUrl, toolLicensesPolicy().dorado.url);
  assert.ok(disallowedUse("dorado", "commercial", "de")?.summary.includes("Forschungszwecken"));

  const cyriusCommercial = disallowedUse("cyrius", "commercial", "en");
  assert.equal(cyriusCommercial?.licenseName, toolLicensesPolicy().cyrius.license_name);
  assert.equal(cyriusCommercial?.licenseUrl, toolLicensesPolicy().cyrius.license_url);
  assert.ok(disallowedUse("cyrius", "commercial", "fr")?.summary.includes("non commercial"));

  const iobioCommercial = disallowedUse("gene_iobio", "commercial", "en");
  assert.equal(iobioCommercial?.summary, toolLicensesPolicy().gene_iobio.license_summary);
  assert.equal(iobioCommercial?.licenseUrl, toolLicensesPolicy().gene_iobio.license_url);
  assert.ok(disallowedUse("gene_iobio", "commercial", "de")?.summary.includes("kostenlos"));
  assert.ok(disallowedUse("gene_iobio", "commercial", "fr")?.summary.includes("gratuit"));
  assert.ok(disallowedUse("gene_iobio", "commercial", "pt-BR")?.summary.includes("gratuito"));
  assert.ok(disallowedUse("PGS000027", "commercial", "de")?.summary.includes("akademische Forschung"));

  // Unrestricted and unverified resources must never be blocked under commercial.
  const commercialNotBlocked = [
    "clinvar",
    "alphamissense",
    "phylop",
    "dbsnp",
    "cytobands",
    "gene-map",
    "vep",
    "ybrowse",
    "gnomad_v4",
    "gerp_hg38",
    "paraphase",
    "bootstrap",
    "aadr",
    "ancestry",
    "microarray",
    "gnomad_v2",
    "gerp_hg19",
  ];
  for (const id of commercialNotBlocked) {
    assert.equal(disallowedUse(id, "commercial", "en"), undefined, `did not expect ${id} to be blocked`);
  }

  // Personal allows all non-academic-only resources/tools; PGS000027 is academic-only.
  for (const id of commercialBlocked.filter((item) => item !== "PGS000027")) {
    assert.equal(disallowedUse(id, "personal", "en"), undefined, `personal must not block ${id}`);
  }
  assert.ok(disallowedUse("PGS000027", "personal", "en"));

  // Academic allows everything including PGS000027.
  for (const id of commercialBlocked) {
    assert.equal(disallowedUse(id, "academic", "en"), undefined, `academic must not block ${id}`);
  }
});

test("disallowedForOperation and allOperationsDisallowed follow central policy", () => {
  assert.deepEqual(
    disallowedForOperation("health/acmg", "commercial", "en").map((item) => item.id),
    ["revel", "spliceai"]
  );
  assert.deepEqual(
    disallowedForOperation("health/cyp2d6", "commercial", "en").map((item) => item.id),
    ["cyrius"]
  );
  assert.deepEqual(
    disallowedForOperation("reads/basecall", "commercial", "en").map((item) => item.id),
    ["dorado"]
  );
  assert.deepEqual(
    disallowedForOperation("annotate/cadd", "commercial", "en").map((item) => item.id),
    ["cadd"]
  );
  assert.deepEqual(
    disallowedForOperation("annotate/pharmgkb", "commercial", "en").map((item) => item.id),
    ["pharmgkb"]
  );
  assert.deepEqual(disallowedForOperation("annotate/clinvar", "commercial", "en"), []);
  assert.deepEqual(disallowedForOperation("health/hla", "commercial", "en"), []);
  assert.deepEqual(disallowedForOperation("call/small", "commercial", "en"), []);
  assert.deepEqual(disallowedForOperation("health/acmg", "personal", "en"), []);
  assert.deepEqual(disallowedForOperation("health/acmg", "academic", "en"), []);

  assert.equal(allOperationsDisallowed(["annotate/pharmgkb"], "commercial"), true);
  assert.equal(allOperationsDisallowed(["health/hla", "health/cyp2d6"], "commercial"), false);
  assert.equal(allOperationsDisallowed(["annotate/pharmgkb"], "personal"), false);
  assert.equal(allOperationsDisallowed(["annotate/pharmgkb"], { status: "loading" }), false);
});

test("effectiveToolDrafts overlays untouched schema defaults while respecting explicit edits", () => {
  const schema = {
    properties: {
      annotations: { type: "string", default: "clinvar,gnomad,revel,alphamissense" },
      tree: { type: "string", default: "phylotree-fu-rcrs" },
    },
  };
  const untouched = effectiveToolDrafts(schema, {});
  assert.equal(untouched.annotations, "clinvar,gnomad,revel,alphamissense");
  assert.equal(disallowedForDrafts("annotate/chain", untouched, "commercial").annotations?.id, "revel");

  const cleared = effectiveToolDrafts(schema, { annotations: "" });
  assert.equal(cleared.annotations, "");
  assert.deepEqual(disallowedForDrafts("annotate/chain", cleared, "commercial"), {});

  const removedRevel = effectiveToolDrafts(schema, { annotations: "clinvar,gnomad,alphamissense" });
  assert.deepEqual(disallowedForDrafts("annotate/chain", removedRevel, "commercial"), {});
});

test("Clair3 Rerio pinned models and local directory paths are gated under commercial without blocking non-Rerio models", () => {
  assert.equal(clair3ModelPolicyId("r1041_e82_400bps_sup_v500"), "clair3_models_rerio");
  assert.equal(clair3ModelPolicyId("clair3:r1041_e82_400bps_sup_v500"), "clair3_models_rerio");
  assert.equal(clair3ModelPolicyId("/models/r1041_e82_400bps_sup_v500"), "clair3_models_rerio");
  assert.equal(clair3ModelPolicyId("/models/r1041_e82_400bps_sup_v500/"), "clair3_models_rerio");
  assert.equal(clair3ModelPolicyId("C:\\models\\r1041_e82_400bps_sup_v500\\"), "clair3_models_rerio");
  assert.equal(clair3ModelPolicyId("r104_e81_hac_g5015"), "clair3_models_rerio");
  assert.equal(clair3ModelPolicyId("ont"), undefined);
  assert.equal(clair3ModelPolicyId("/models/ont"), undefined);
  assert.equal(clair3ModelPolicyId("C:\\models\\ont\\"), undefined);
  assert.equal(clair3ModelPolicyId("ont_guppy5"), undefined);
  assert.equal(clair3ModelPolicyId("r941_prom_sup_g5014"), undefined);

  const rerioCommercial = disallowedForChoice("call/small", "model", "r1041_e82_400bps_sup_v500", "commercial", "en");
  assert.equal(rerioCommercial?.id, "clair3_models_rerio");
  assert.equal(rerioCommercial?.licenseUrl, resourceLicense("clair3_models_rerio")?.license_url);
  assert.equal(
    disallowedForChoice("call/small", "model", "/models/r1041_e82_400bps_sup_v500", "commercial", "en")?.id,
    "clair3_models_rerio"
  );
  assert.equal(
    disallowedForChoice("call/small", "model", "C:\\models\\r1041_e82_400bps_sup_v500\\", "commercial", "en")?.id,
    "clair3_models_rerio"
  );

  assert.equal(disallowedForChoice("call/small", "model", "ont", "commercial", "en"), undefined);
  assert.equal(disallowedForChoice("call/small", "model", "/models/ont", "commercial", "en"), undefined);
  assert.equal(disallowedForChoice("call/small", "model", "r1041_e82_400bps_sup_v500", "personal", "en"), undefined);
  assert.equal(disallowedForChoice("call/small", "model", "r1041_e82_400bps_sup_v500", "academic", "en"), undefined);

  const draftBlocked = disallowedForDrafts(
    "call/small",
    { caller: "clair3", model: "/models/r1041_e82_400bps_sup_v500/" },
    "commercial"
  );
  assert.equal(draftBlocked.model?.id, "clair3_models_rerio");
  assert.deepEqual(disallowedForDrafts("call/small", { caller: "clair3", model: "/models/ont" }, "commercial"), {});
});

test("disallowedForChoice and disallowedForDrafts gate restricted options per use_type", () => {
  assert.equal(disallowedForChoice("annotate/chain", "annotations", "cadd", "commercial", "en")?.id, "cadd");
  assert.equal(disallowedForChoice("annotate/chain", "annotations", "clinvar", "commercial", "en"), undefined);
  assert.equal(disallowedForChoice("lineage/mt", "tree", "mitotree-rcrs", "commercial", "en")?.id, "mitotree_rcrs");
  assert.equal(disallowedForChoice("lineage/mt", "tree", "phylotree-rcrs", "commercial", "en"), undefined);
  assert.equal(disallowedForChoice("health/pgs", "trait", "bmi", "commercial", "en"), undefined);
  assert.equal(disallowedForChoice("health/pgs", "pgs_id", "pgs000027", "commercial", "en")?.id, "PGS000027");
  assert.equal(disallowedForChoice("health/pgs", "pgs_id", "PGS000027", "personal", "en")?.id, "PGS000027");
  assert.equal(disallowedForChoice("health/pgs", "pgs_id", "PGS000027", "academic", "en"), undefined);

  const chainDraft = disallowedForDrafts(
    "annotate/chain",
    { annotations: "clinvar,revel,alphamissense" },
    "commercial"
  );
  assert.equal(chainDraft.annotations?.id, "revel");

  const mtDraft = disallowedForDrafts("lineage/mt", { tree: "phylotree-fu-rcrs, mitotree-rcrs" }, "commercial");
  assert.equal(mtDraft.tree?.id, "mitotree_rcrs");

  const pgsDraft = disallowedForDrafts("health/pgs", { pgs_ids: "PGS000018\nPGS000027" }, "personal");
  assert.equal(pgsDraft.pgs_ids?.id, "PGS000027");
  assert.deepEqual(disallowedForDrafts("health/pgs", { pgs_ids: "PGS000018\nPGS000027" }, "academic"), {});
});

test("dataRowPolicyId maps reference data rows to canonical central policy IDs", () => {
  const inventory: Inventory = {
    status: {
      referenceLibrary: { path: "/ref", exists: true },
      referenceGenomeLibrary: { available: true },
      genomes: [],
      annotations: {
        cadd: { hg38: { installed: false }, hg19: { installed: false } },
        clinvar: { hg38: { installed: false }, hg19: { installed: false } },
        gnomad: { hg38: { installed: false }, hg19: { installed: false } },
        gerp: { hg38: { installed: false }, hg19: { installed: false } },
      },
      gnomadReleases: {
        "2.1.1": { hg38: { installed: false } },
        "4.1": { hg38: { installed: false } },
      },
      vepCache: { versions: [], path: "/ref/vep" },
      bootstrap: { installed: false, availableVersion: "1.0" },
    },
    listing: { genomes: [] },
    removalAllowed: false,
    downloadsAvailable: true,
  };
  const rows = buildDataRows(inventory, []);
  const byId = new Map(rows.map((row) => [row.id, row]));

  const caddRow = byId.get("annotation-cadd");
  assert.ok(caddRow);
  assert.equal(dataRowPolicyId(caddRow, undefined, "hg38"), "cadd");
  assert.ok(disallowedUse(dataRowPolicyId(caddRow, undefined, "hg38"), "commercial"));

  const gnomadRow = byId.get("annotation-gnomad");
  assert.ok(gnomadRow);
  assert.equal(dataRowPolicyId(gnomadRow, "4.1"), "gnomad_v4");
  assert.equal(dataRowPolicyId(gnomadRow, "2.1.1"), "gnomad_v2");

  const gerpRow = byId.get("annotation-gerp");
  assert.ok(gerpRow);
  assert.equal(dataRowPolicyId(gerpRow, undefined, "hg38"), "gerp_hg38");
  assert.equal(dataRowPolicyId(gerpRow, undefined, "hg19"), "gerp_hg19");
});

test("distinctLicenseName omits names already repeating the summary prefix", () => {
  assert.equal(
    distinctLicenseName({
      licenseName: "CC-BY-NC",
      summary: "CC-BY-NC (academic, personal, and non-profit use only).",
    }),
    ""
  );
  assert.equal(
    distinctLicenseName({
      licenseName: "CADD Academic / Non-Commercial License",
      summary: "Free for academic and non-commercial use.",
    }),
    "CADD Academic / Non-Commercial License"
  );
});
