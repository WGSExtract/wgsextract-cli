import assert from "node:assert/strict";
import test from "node:test";
import { collectParams, groupedFields, type InputSchema } from "../src/tools/schema.ts";

const schema: InputSchema = {
  required: ["input"],
  "x-ui-groups": [{ id: "aligner", label: "Aligner" }, { id: "resources", label: "Resources" }],
  properties: {
    input: { type: "string", format: "path", "x-ui-group": "future" },
    aligner: { type: "string", enum: ["auto", "example"], default: "auto", "x-ui-group": "aligner" },
    gpu: { type: ["boolean", "null"], "x-ui-group": "aligner", "x-ui-advanced": true },
    threads: { type: "integer", minimum: 1, "x-ui-group": "resources", "x-ui-order": 2 },
    lanes: { type: "array", items: { type: "string", format: "path" }, minItems: 2 },
  },
};

test("#2006: unknown groups keep required fields reachable and advanced is optional", () => {
  const sections = groupedFields(schema);
  assert.deepEqual(sections.map((section) => [section.label, section.fields.map((field) => field.name)]), [
    ["Essentials", ["input"]], ["Aligner", ["aligner", "gpu"]], ["Resources", ["threads"]], ["Options", ["lanes"]],
  ]);
  assert.equal(sections[1].fields[1].advanced, true);
});

test("#2006: defaults stay omitted while explicit false and arrays retain their types", () => {
  const result = collectParams(schema, { input: "/example/read.bam", gpu: false, threads: "4", lanes: "/r 1\n/r 2", unexpected: "ignored" });
  assert.deepEqual({ ...result.params }, { input: "/example/read.bam", gpu: false, threads: 4, lanes: ["/r 1", "/r 2"] });
  assert.deepEqual(Object.keys(result.errors), []);
  const invalid = collectParams(schema, { threads: "0", lanes: "/r1" });
  assert.deepEqual(Object.keys(invalid.errors).sort(), ["input", "lanes", "threads"]);
});
