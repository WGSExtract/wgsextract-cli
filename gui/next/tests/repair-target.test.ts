import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import type { GenomeFile } from "../src/library.ts";
import type { Description } from "../src/tools/api.ts";
const repairOperations = JSON.parse(
  readFileSync(new URL("./fixtures/repair-operations.json", import.meta.url), "utf8")
) as Record<string, Description>;
import { fileLinkSlug, personLinkSlug, setUseNamesInLinks, syncRouteEntities } from "../src/router.ts";
import { libraryRepairContext, repairDraft, repairTarget } from "../src/tools/context.ts";

const person = { id: "repair-person", name: "Synthetic # % + ü" };
const file = { id: "repair-file", name: "unsorted # % + ü.vcf" };
const path = "/fixture/unsorted # % + ü.vcf";

for (const op of ["reads/index", "reads/sort", "vcf/index", "vcf/compress", "vcf/sort"] as const) {
  for (const assigned of [true, false]) {
    test(`repairTarget: ${op} keeps ${assigned ? "person-owned" : "unassigned"} file context and private draft`, () => {
      setUseNamesInLinks(true);
      syncRouteEntities(assigned ? [{ ...person, files: [file] }] : [], assigned ? [] : [file]);
      const target = repairTarget({ repair: { op, path, params: { input: path, new_copy: true } } }, "inspect", {
        person: assigned ? person : undefined,
        file,
      });
      assert.ok(target);
      const url = new URL(target.href, "http://localhost");
      const segments = url.pathname.split("/");
      assert.equal(decodeURIComponent(segments[4] ?? ""), assigned ? personLinkSlug(person) : "unassigned");
      assert.equal(decodeURIComponent(segments[5] ?? ""), fileLinkSlug(file));
      assert.equal(url.searchParams.get("op"), op);
      assert.equal(url.hash, "");
      assert.equal(target.href.includes("/fixture/"), false);
      assert.equal(url.searchParams.has("input"), false);
      target.remember?.();
      assert.deepEqual(
        repairDraft(
          op,
          url.searchParams.get("repair"),
          repairOperations[op]?.params ?? assert.fail(`Missing schema: ${op}`)
        ),
        {
          [op.startsWith("vcf/") ? "vcf_input" : "input"]: path,
          ...(op === "vcf/sort" || op === "vcf/compress" ? { new_copy: true } : {}),
        }
      );
    });
  }
}

test("repairTarget: reference repairs do not select the genome file that needs the reference", () => {
  const context = { person, file };
  const target = repairTarget(
    { repair: { op: "ref/index", path: "/fixture/ref.fa", params: { ref: "/fixture/ref.fa" } } },
    "inspect",
    context
  );
  assert.ok(target);
  const url = new URL(target.href, "http://localhost");
  assert.equal(url.pathname, "/next/task/reference-files");
  assert.equal(url.searchParams.get("op"), "ref/index");
  target.remember?.();
  assert.deepEqual(
    repairDraft("ref/index", url.searchParams.get("repair"), { properties: { ref: { type: "string" } } }),
    { ref: "/fixture/ref.fa" }
  );
  assert.equal(repairTarget({ repair_op: "ref/list" }, "inspect", context)?.href, "/next/references/genomes");
  const download = repairTarget(
    { repair: { op: "ref/get", path: "", params: { genome: "ref # % + ü" } } },
    "inspect",
    context
  );
  assert.equal(new URL(download?.href ?? "", "http://localhost").searchParams.get("genome"), "ref # % + ü");
});

test("repairTarget: diagnostics without Library context still restore their path and refuse unsupported targets", () => {
  const target = repairTarget({ repair_op: "vcf/sort", path }, "vcf/index");
  assert.ok(target);
  const url = new URL(target.href, "http://localhost");
  assert.equal(url.pathname, "/next/task/check");
  assert.equal(url.searchParams.get("op"), "vcf/sort");
  target.remember?.();
  assert.deepEqual(
    repairDraft("vcf/sort", url.searchParams.get("repair"), { properties: { input: { type: "string" } } }),
    { input: path }
  );
  assert.equal(repairTarget({ repair_op: "vcf/sort", path }, "vcf/sort"), undefined);
  assert.equal(repairTarget({ repair_op: "unknown", path }, ""), undefined);
  assert.equal(
    repairTarget({ repair: { op: "vcf/sort", path, params: { input: path }, requires_consent: true } }, ""),
    undefined
  );
});

test("repairDraft: VCF aliases select the primary source without changing explicit override precedence", () => {
  const schema = repairOperations["vcf/sort"]?.params;
  assert.ok(schema);
  const inputs: Record<string, string>[] = [
    { input: path },
    { vcf_input: path },
    { input: "/fixture/ignored.vcf", vcf_input: path },
  ];
  for (const params of inputs) {
    const target = repairTarget({ repair: { op: "vcf/sort", path, params } }, "inspect");
    assert.ok(target);
    target.remember?.();
    const url = new URL(target.href, "http://localhost");
    assert.deepEqual(repairDraft("vcf/sort", url.searchParams.get("repair"), schema), { vcf_input: path });
  }
});

test("libraryRepairContext: identical names resolve by affected path and ambiguous or removed paths do not select a file", () => {
  const first: GenomeFile = { ...file, location: path, tag: "VCF", size_gb: 0.001, status: "ready" };
  const second = { ...first, id: "second", location: "/fixture/other/" + file.name };
  const owner = { ...person, files: [first] };
  const other = { id: "other", name: person.name, files: [second] };
  const diagnostic = { repair: { op: "vcf/sort" as const, path, params: { input: path } } };
  assert.deepEqual(libraryRepairContext(diagnostic, [other, owner]), { person: owner, file: first });
  assert.deepEqual(libraryRepairContext(diagnostic, [other], [first]), { file: first });
  assert.equal(libraryRepairContext(diagnostic, [other]), undefined);
  assert.equal(libraryRepairContext(diagnostic, [owner], [first]), undefined);
});
