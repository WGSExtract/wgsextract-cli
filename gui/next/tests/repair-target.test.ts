import assert from "node:assert/strict";
import test from "node:test";
import { fileLinkSlug, personLinkSlug, setUseNamesInLinks, syncRouteEntities } from "../src/router.ts";
import { repairDraft, repairTarget } from "../src/tools/context.ts";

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
        repairDraft(op, url.searchParams.get("repair"), {
          properties: { input: { type: "string" }, new_copy: { type: "boolean" } },
        }),
        { input: path, new_copy: true }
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
