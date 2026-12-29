import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import test from "node:test";
import { taskOnlyTools } from "../src/tasks/registry.ts";
import { catalog } from "../src/tools/catalog.ts";
import { aadrSampleIdError, microarrayOutputPreview } from "../src/guided/microarray-formats.ts";
import { hasOperationLabel, jobTitle } from "../src/jobs/details.ts";
import { choiceLabel, hasChoiceLabel } from "../src/tools/choice-labels.ts";
import { recipeCompatibility } from "../src/tools/compatibility.ts";
import { perOperationCopy } from "../src/tools/operation-field-copy.ts";
import { localizedCopy } from "../src/locale.ts";
import { fieldHelp, hasFieldLabel } from "../src/tools/recipe-copy.ts";
import { ref, region } from "../src/tools/recipe-shared.ts";
import { recipeFor, resolveRows, scoresOp } from "../src/tools/recipes.ts";
import { fieldType, groupedFields } from "../src/tools/schema.ts";
import { sourceRule } from "../src/tools/multi-sources.ts";
import { recipeMode } from "../src/tools/recipe-modes.ts";
import { caveatHelpDrops, sharedFieldMeanings } from "./field-audit.ts";

// Schema help that warns about an unsafe or overriding choice, and the wording its desktop help must keep.
const strongCaution = /\b(?:unsafe|bias(?:es|ed)?|bypass\w*|not recommended|non-commercial|despite|even when)\b/i;
const keptCaution = /\b(?:unsafe|bias|not recommended|non-commercial|even when|bypass|refused|overrid\w*|only)\b/i;
const caveat = /\b(?:can change|restrict(?:s|ed|ing)?|also writ(?:e|es|ing)|overrid(?:e|es|ing)|deprecated|ignored)\b/i;
const cliHelp = /--[a-z]|\x60\x60|\bNone\s/i;
// #2282: CLI help with one of these words states a restriction, precondition or risk that desktop help must keep.
const caveatWords =
  /\b(?:only|not|incompatible|bias(?:es|ed)?|overrid(?:e|es|ing)|bypass(?:es|ing)?|requires?|must|unless|whole-genome|exomes?|risks?|unsafe|warnings?|needs?|never|refused|GRCh\d+|hg(?:19|38))\b/i;
const extraScoreFile = {
  label: [/score cutoff.*extra variant file/i],
  help: [/also write/i, /at or above/i, /separate file/i],
};
const extraGvcf = {
  label: [/matching sites/i],
  help: [/also write a gvcf/i, /reference evidence/i, /variant vcf stays unchanged/i],
};
const outputSample = { label: [/output read.group sample/i], help: [/output read group/i, /sample name/i] };
const buildOverride = { label: [/build override/i], help: [/use the detected build/i] };
const panelRegion = { help: [/panel/i, /restricts/i] };
const variantInputOverride = { help: [/input file/i, /takes precedence/i] };
const requiredCopy = {
  "call/cnv.vcf_input": {
    label: [/^Variant file$/],
    help: [
      /^Optionally choose an SNV VCF for allele-frequency and loss-of-heterozygosity analysis with CNVpytor or Spectre\.$/,
    ],
  },
  "call/cnv.long_read": {
    label: [/^Long-read data$/],
    help: [/^Uses Spectre for copy-number calling on long-read data\.$/],
  },
  "call/cnv.bin_size": {
    label: [/^Bin size \(bases\)$/],
    help: [/^Applies only to CNVpytor\. Defaults to 10,000 bases; must be a positive multiple of 100\.$/],
  },
  "call/all.cnv_caller": { label: [/^Copy-number caller$/] },
  "reads/merge.sample": outputSample,
  "reads/convert.sample": outputSample,
  "reads/convert.se": { label: [/unpaired/i, /file name/i], help: [/output file/i, /without a mate/i] },
  "reads/extract.fastq": { label: [/also write fastq/i], help: [/also write/i, /singletons/i] },
  "reads/extract.poz": {
    label: [/restrict.*built-in y marker/i],
    help: [/only y reads/i, /combbed/i, /mcdonald/i, /poznik/i],
  },
  "lookup/gene.export": { help: [/also write/i, /tsv/i, /filter/i] },
  "lineage/mt.tree": { help: [/non-commercial/i] },
  "lineage/y.ancient": { help: [/ancient.dna marker tables/i, /low-pass/i] },
  "lineage/y.assume_reference": { help: [/bias/i, /unsafe/i] },
  "lineage/y-str.build": buildOverride,
  "methylation/pileup.context": { help: [/cpg sites or all cytosines/i, /overrides the configured setting/i] },
  "methylation/pileup.hydroxymethyl": { help: [/also report 5hmc/i, /overriding the configured setting/i] },
  "methylation/pileup.table_format": { help: [/parquet also saves/i, /separate parquet file/i] },
  "microarray/make.call_reasons": { help: [/also write/i, /why markers were left blank/i] },
  "consensus/to-gvcf.sample": { label: [/output vcf sample/i], help: [/genotype column/i, /output vcf/i] },
  "ref/index.preset": {
    label: [/long-read index preset/i],
    help: [/align your long reads/i, /for minimap2.*leave it blank for other aligners/i, /13 GB of memory/i],
  },
  "ref/index.ref": { label: [/reference fasta/i], help: [/index files.*alongside/i] },
  "library/facts/unset.platform": { label: [/clear.*platform override/i], help: [/remove/i] },
  "library/facts/unset.sex": { label: [/clear.*sex override/i], help: [/remove/i] },
  "health/pgs.scoring_file": { help: [/instead of a catalog score/i, /selected build/i] },
  "health/pgs.pgs_ids": { label: [/multiple catalog ids/i], help: [/one pgs catalog id per line/i, /order/i] },
  "health/pgs.keep_ambiguous": { help: [/forward strand was independently verified/i] },
  "microarray/make.assume_hom_ref": { help: [/confidently called/i, /leave unreported sites blank/i] },
  "annotate/alphamissense.min_score": extraScoreFile,
  "annotate/cadd.min_score": extraScoreFile,
  "call/all.reference_evidence": { help: [/replaces the separate snp and indel vcfs/i] },
  "health/callability.exons": { label: [/exon model tsv path/i], help: [/override the built-in exon model/i] },
  "call/small.model": { help: [/same basecaller/i, /overrides the configured model/i] },
  "call/small.model_type": {
    help: [
      /detects ont reads and ultima flow data/i,
      /otherwise uses wgs/i,
      /pacbio hifi or exome \(wes\) explicitly for hifi\/ccs reads or exomes/i,
    ],
  },
  "call/small.reference_evidence": extraGvcf,
  "vcf/filter.region": panelRegion,
  "call/small.scatter": { label: [/ultima flow-mode/i], help: [/opt in/i, /can change genotypes and annotations/i] },
  "annotate/gerp.min_score": extraScoreFile,
  "annotate/gnomad.max_af": { label: [/rare-variant file/i], help: [/also write/i, /annotated vcf keeps all calls/i] },
  "health/pgx.alignment": { help: [/same sample/i, /replaces any companion gvcf/i] },
  "call/phase.haplotag": { label: [/also export/i], help: [/separate bam or cram/i, /phase-block tags/i] },
  "call/impute.vcf_input": {
    label: [/genotype vcf/i],
    help: [/genotype-only vcf/i, /instead of an aligned bam or cram/i],
  },
  "call/phase.vcf_input": { help: [/together with the aligned reads/i] },
  "annotate/phylop.min_score": extraScoreFile,
  "annotate/revel.min_score": extraScoreFile,
  "vcf/export.region": panelRegion,
  "vcf/trio.proband": { label: [/child/i], help: [/overrides any alternative child input/i] },
};

// Use the CLI interpreter, and optionally pass an isolated desktop URL to check its wire schema too.
const cli = `
import json
import sys
sys.path.insert(0, "src")
from pathlib import Path
from wgsextract_cli.api._specs.reads import REGION_FORMATS
from wgsextract_cli.api._params import param_fields
from wgsextract_cli.api._specs.microarray import MicroarrayLiftoverParams, MicroarrayMakeParams
from wgsextract_cli.api._specs.call_variants import CALL_TYPES
from wgsextract_cli.commands.microarray.make import _output_units
from wgsextract_cli.commands.microarray import reuse
from wgsextract_cli.commands.annotate.chain import _VCF_STEPS
from wgsextract_cli.core.gene_lists import builtin_ids
from wgsextract_cli.core.haplogrep_trees import MANIFEST as HAPLOGREP_TREES
from wgsextract_cli.core.microarray.aadr import aadr_panel, validate_aadr_sample_id
from wgsextract_cli.core.microarray.formats import FORMAT_ALIASES, resolve_format_key
from wgsextract_cli.core.pgs import CURATED
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.server.operations import operations
from wgsextract_cli.ydna.yleaf_native.trees import TREE_IDS as YDNA_TREE_IDS

def microarray_formats(candidates):
    for candidate in candidates:
        try:
            if aadr_panel(candidate) is None:
                resolve_format_key(candidate)
        except UsageError:
            continue
        yield candidate

def preview_contract(cases):
    results = {}
    for formats_csv in cases:
        items = formats_csv.split(",")
        aadr = any(aadr_panel(item) for item in items)
        units, _ = _output_units(
            MicroarrayMakeParams(input=Path("/tmp/sample.vcf.gz"), formats=formats_csv),
            "/tmp",
            "sample",
            {},
            aadr,
            None,
        )
        results[formats_csv] = {
            "retainsCombinedKit": reuse.COMBINED in units,
            "aadrPanels": sum(1 for key in units if key.startswith("aadr_")),
            "kitCount": sum(1 for key in units if not key.startswith("aadr_")),
        }
    return results

def aadr_sample_contract(samples):
    results = {}
    for sample in samples:
        try:
            validate_aadr_sample_id(sample)
            results[sample] = True
        except WGSExtractError:
            results[sample] = False
    return results

payload = json.load(sys.stdin)
requested = payload["formats"]
build_choices = {
    f"microarray/liftover.{field.name}": [
        value for value in ("36", "37", "38", "t2t") if field.spec.cli_type(value) == value
    ]
    for field in param_fields(MicroarrayLiftoverParams)
    if field.name in {"target", "source_build"}
}
tokens = {
    **build_choices,
    "report/hirisplex-s.build": ["GRCh37", "GRCh38", "CHM13v2.0"],
    "reads/region.formats": REGION_FORMATS,
    "microarray/make.formats": list(microarray_formats(set(FORMAT_ALIASES) | set(requested))),
    "report/make.gene_list": list(builtin_ids()),
    "health/pgs.trait": list(CURATED),
    "call/all.types": CALL_TYPES,
    "annotate/chain.annotations": [*_VCF_STEPS, "vep", "gtex"],
    "lineage/y.tree": list(YDNA_TREE_IDS),
    "lineage/mt.tree": list(HAPLOGREP_TREES["trees"]),
}
print(json.dumps({
    "operations": {key: value.describe_http(False) for key, value in operations().items()},
    "tokens": tokens,
    "microarrayUnits": preview_contract(payload["previewCases"]),
    "aadrSampleIds": aadr_sample_contract(payload["aadrSampleCases"]),
}))
`;

async function desktopSchemas(url) {
  const origin = new URL(url);
  assert.ok(origin.protocol === "http:" && origin.hostname === "127.0.0.1", "Use an isolated loopback desktop host");
  const index = await fetch(new URL("/next/", origin), {
    redirect: "error",
    signal: globalThis.AbortSignal.timeout(30_000),
  });
  assert.ok(index.ok);
  const token = (await index.text()).match(/<meta name="gfc-api-token" content="([^"]+)"/)?.[1];
  assert.ok(token);
  return async (op) => {
    const path = `/v1/ops/${op}`;
    const response = await fetch(new URL(path, origin), {
      headers: { "x-gfc-token": token },
      redirect: "error",
      signal: globalThis.AbortSignal.timeout(30_000),
    });
    assert.ok(response.ok, `${path}: HTTP ${response.status}`);
    return response.json();
  };
}

test("every Tools recipe uses the CLI’s schema, field types and accepted choices", async () => {
  const formats = recipeFor("microarray/make", "microarray")?.rows.find(
    (row) => typeof row !== "string" && row.name === "formats"
  );
  const previewCases = [
    "23andme_v5",
    "all,23andme_v5,23andme_v35",
    "aadr_1240k",
    "aadr_ho,aadr_1240k",
    "23andme_v5,aadr_1240k",
    "all,23andme_v5,aadr_1240k",
    "combined_v3,aadr_1240k",
  ];
  const aadrSampleCases = [
    "sample",
    "a",
    "0",
    "research_01",
    "sample-1.a",
    "A" + "0".repeat(38),
    "research 01",
    "-leading",
    "_leading",
    ".leading",
    "a" + "0".repeat(39),
    "sample/1",
    "café",
  ];
  const { operations, tokens, microarrayUnits, aadrSampleIds } = JSON.parse(
    execFileSync(process.argv[2] ?? "python3", ["-c", cli], {
      cwd: new URL("../../../", import.meta.url),
      encoding: "utf8",
      maxBuffer: 8 * 1024 * 1024,
      timeout: 30_000,
      killSignal: "SIGKILL",
      input: JSON.stringify({
        formats: typeof formats === "object" ? formats.choices.map(({ value }) => value) : [],
        previewCases,
        aadrSampleCases,
      }),
    })
  );
  for (const sample of aadrSampleCases) {
    assert.equal(
      aadrSampleIdError(sample) === undefined,
      aadrSampleIds[sample],
      `AADR sample label parity mismatch for ${JSON.stringify(sample)}`
    );
  }
  for (const csv of previewCases) {
    const preview = microarrayOutputPreview(csv.split(","));
    assert.deepEqual(
      {
        retainsCombinedKit: preview.retainsCombinedKit,
        aadrPanels: preview.researchPanelCount,
        kitCount: preview.kitCount,
      },
      microarrayUnits[csv],
      `preview mismatch for ${csv}`
    );
  }
  const describe = process.argv[3] ? await desktopSchemas(process.argv[3]) : (op) => operations[op];
  const unindex = await describe("vcf/unindex");
  assert.equal(unindex.destructive, true, "Removing a variant index must remain a destructive operation");
  const expectedCopy = new Set(Object.keys(requiredCopy));
  const allTools = [...catalog, ...taskOnlyTools];
  for (const { slug, ops } of allTools) {
    for (const op of slug === "scores" ? [scoresOp, ...ops] : ops) {
      const recipe = recipeFor(op, slug);
      assert.ok(recipe, `${slug} / ${op} has no presentation recipe`);
      assert.ok(recipe.summary.trim(), `${op} has no plain-language summary`);
      const { params } = await describe(op);
      if (op === "health/pgs") {
        const options = recipeMode(op, params).options.map(({ value }) => value);
        for (const name of params["x-ui-input-alternatives"].flat(2)) assert.ok(options.includes(name), name);
        assert.ok(options.includes("scoring_file"));
        assert.equal(fieldType(params.properties.pgs_ids), "array");
        assert.equal(fieldType(params.properties.pgs_ids.items), "string");
      }
      for (const [name, field] of Object.entries(params.properties)) {
        if (fieldType(field) === "array" && field.items?.format === "path")
          assert.equal(sourceRule(op, params)?.field, name, `${op}.${name} needs a multi-source picker`);
      }
      if (recipe.dryRun) assert.equal(params.properties.dry_run?.type, "boolean", `${op} dry run is unavailable`);
      for (const role of Object.keys(recipe.sourceRoles ?? {}))
        assert.equal(params.properties[role]?.format, "path", `${op}.${role} is not a supported role input`);
      const names = new Set();
      for (const row of recipe.rows) {
        const name = typeof row === "string" ? row : row.name;
        const schema = params.properties[name];
        assert.ok(schema, `${op}.${name} is not in the live schema`);
        assert.ok(!names.has(name), `${op}.${name} is listed twice`);
        names.add(name);
      }
      for (const field of resolveRows(params, recipe, op)) {
        const { name, schema, presentation, advanced } = field;
        const key = `${op}.${name}`;
        if (presentation?.reorder)
          assert.ok(
            key === "health/pgs.pgs_ids" || (key === "annotate/chain.annotations" && slug === "scores"),
            `${key} needs explicit support for order`
          );
        const description = `${schema.description ?? ""} ${schema["x-ui-help"] ?? ""}`;
        const contract = Object.hasOwn(requiredCopy, key)
          ? requiredCopy[key]
          : name === "vcf_input" && /\boverrides input\b/i.test(description)
            ? variantInputOverride
            : undefined;
        if (presentation?.label && caveat.test(description))
          assert.ok(contract, `${key} needs a copy contract for its schema caveat`);
        if (contract) {
          expectedCopy.delete(key);
          for (const [part, patterns] of Object.entries(contract)) {
            for (const pattern of patterns)
              assert.match(presentation?.[part] ?? field[part] ?? "", pattern, `${key} ${part} must keep ${pattern}`);
          }
        }
        if (advanced) continue;
        assert.ok(presentation?.label, `${key} needs a main-row label`);
        assert.ok(presentation.help?.trim(), `${key} needs main-row help`);
        assert.doesNotMatch(presentation.help, cliHelp, `${key} main-row help must use desktop language`);
        if (presentation.control === "switch") assert.equal(fieldType(schema), "boolean", key);
        if (presentation.control === "segments") {
          assert.equal(fieldType(schema), "string", key);
          assert.ok(schema.enum?.length, `${key} needs an enum for its segments`);
        }
        const allowed = schema.enum ?? schema.items?.enum ?? tokens[key];
        const choices = [
          ...(presentation.choices ?? []),
          ...(presentation.finalExport ? [presentation.finalExport] : []),
        ];
        for (const choice of choices) assert.ok(allowed?.includes(choice.value), `${key}: ${choice.value} unavailable`);
      }
    }
  }
  assert.deepEqual([...expectedCopy], [], "Copy contracts must refer to existing recipe fields");

  // #2282: rendered fields whose CLI help states a caveat keep it in specific desktop help, unless in caveatHelpDrops.
  const genericHelp = new Set(
    [
      fieldHelp("input"),
      fieldHelp("inputs"),
      fieldHelp("output"),
      localizedCopy(region.help),
      localizedCopy(ref.help),
    ].filter(Boolean)
  );
  const unusedDrops = new Set(Object.keys(caveatHelpDrops));
  for (const { slug, ops } of allTools) {
    for (const op of slug === "scores" ? [scoresOp, ...ops] : ops) {
      const { params } = await describe(op);
      for (const { name, schema, presentation, help } of resolveRows(params, recipeFor(op, slug), op)) {
        const spec = schema["x-ui-help"] ?? schema.description ?? "";
        if (!caveatWords.test(spec)) continue;
        const key = `${op}.${name}`;
        const shown = (presentation?.help ?? help ?? "").trim();
        const specific = Boolean(shown) && !genericHelp.has(shown);
        if (Object.hasOwn(caveatHelpDrops, key)) {
          unusedDrops.delete(key);
          assert.ok(!specific, `${key} now has specific help: remove it from caveatHelpDrops`);
          continue;
        }
        assert.ok(specific, `${key} must keep this caveat in specific desktop help: ${spec}`);
      }
    }
  }
  assert.deepEqual([...unusedDrops], [], "caveatHelpDrops must name rendered fields whose CLI help states a caveat");

  // #2282: every live API op, schema field and enum value has a humanised label.
  const lowercaseId = /^[a-z][a-z0-9-]*$/;
  const allowedSlash = /\b(?:A\/T|C\/G)\b/g;
  const checkLabel = (label, context, allowSlash = false) => {
    assert.ok(label.trim(), `${context}: empty label`);
    assert.ok(!label.includes("_"), `${context}: label contains '_': ${JSON.stringify(label)}`);
    assert.ok(
      !(allowSlash ? label.replace(allowedSlash, "") : label).includes("/"),
      `${context}: label contains '/': ${JSON.stringify(label)}`
    );
    if (label !== "vep-rs") {
      assert.ok(!lowercaseId.test(label), `${context}: all-lowercase identifier label: ${JSON.stringify(label)}`);
    }
  };
  // #2282: reused field names are audited; per-operation names have copy for exactly the live operations.
  const fieldUsers = new Map();
  for (const [op, description] of Object.entries(operations))
    for (const name of Object.keys(description.params.properties))
      fieldUsers.set(name, [...(fieldUsers.get(name) ?? []), op]);
  for (const [name, ops] of fieldUsers) {
    if (ops.length > 1)
      assert.ok(
        Object.hasOwn(sharedFieldMeanings, name) || Object.hasOwn(perOperationCopy, name),
        `${name} is used by ${ops.join(", ")}: audit whether it means the same in each operation`
      );
  }
  for (const [name, byOp] of Object.entries(perOperationCopy))
    assert.deepEqual(Object.keys(byOp).sort(), [...(fieldUsers.get(name) ?? [])].sort(), `${name} operations`);
  for (const [op, description] of Object.entries(operations)) {
    const slug = allTools.find(({ ops }) => ops.includes(op))?.slug;
    for (const field of resolveRows(description.params, slug && recipeFor(op, slug), op)) {
      if (!strongCaution.test(`${field.schema["x-ui-help"] ?? field.schema.description ?? ""}`)) continue;
      assert.match(
        field.presentation?.help ?? field.help ?? "",
        keptCaution,
        `${op}.${field.name} must keep its caution`
      );
    }
  }
  for (const [op, description] of Object.entries(operations)) {
    assert.ok(hasOperationLabel(op), `Live API op ${op} is missing a humanised label`);
    checkLabel(jobTitle({ op }), `op ${op}`);
    for (const field of groupedFields(description.params, op).flatMap(({ fields }) => fields)) {
      assert.ok(hasFieldLabel(field.name, op), `Live API field ${op}.${field.name} is missing a humanised label`);
      checkLabel(field.label, `field ${op}.${field.name}`, true);
      for (const value of [...(field.schema.enum ?? []), ...(field.schema.items?.enum ?? [])]) {
        if (typeof value !== "string") continue;
        assert.ok(
          hasChoiceLabel(value, { op, field: field.name }),
          `Live API enum ${op}.${field.name}=${value} is missing a humanised label`
        );
        checkLabel(choiceLabel(value, { op, field: field.name }), `enum ${op}.${field.name}=${value}`);
        if ((op === "call/cnv" && field.name === "caller") || (op === "call/all" && field.name === "cnv_caller")) {
          const expectedLabels = { cnvpytor: "CNVpytor", spectre: "Spectre" };
          if (Object.hasOwn(expectedLabels, value))
            assert.equal(
              choiceLabel(value, { op, field: field.name }),
              expectedLabels[value],
              `${op}.${field.name}=${value}`
            );
        }
      }
    }
    const compat = recipeCompatibility(op, description.params);
    if (compat) {
      for (const build of compat.builds) checkLabel(build, `compat build ${op}`);
      for (const platform of compat.platforms) checkLabel(platform, `compat platform ${op}`);
    }
  }
});
