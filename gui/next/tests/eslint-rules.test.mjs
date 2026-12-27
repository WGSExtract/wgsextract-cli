import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { ESLint } from "eslint";

const root = fileURLToPath(new URL("..", import.meta.url));

test("lint rejects non-null assertions in Next UI TypeScript", async () => {
  const eslint = new ESLint({ cwd: root });
  const code = "export function first(values: string[] | undefined): string {\n  return values![0];\n}\n";
  // An existing project file keeps type-aware linting on its normal tsconfig.
  const [result] = await eslint.lintText(code, { filePath: `${root}src/json.ts` });
  const rules = result.messages.map((message) => message.ruleId);
  assert.deepEqual(rules, ["@typescript-eslint/no-non-null-assertion"]);
});

test("lint rejects hard-coded English text in Svelte markup while allowing localized expressions and acronyms", async () => {
  const eslint = new ESLint({ cwd: root });
  const bad = '<script lang="ts"></script>\n<p>View result</p>\n';
  const [badResult] = await eslint.lintText(bad, { filePath: `${root}src/components/StateEmpty.svelte` });
  assert.ok(
    badResult.messages.some((item) => item.ruleId === "wgse/no-hardcoded-svelte-text"),
    `expected wgse/no-hardcoded-svelte-text, got ${JSON.stringify(badResult.messages)}`
  );

  const ok =
    '<script lang="ts">\n  import { message } from "../locale.ts";\n</script>\n<p>{message("next.shell.open")} <span>VCF</span> <code>raw_flag</code></p>\n';
  const [okResult] = await eslint.lintText(ok, { filePath: `${root}src/components/StateEmpty.svelte` });
  assert.deepEqual(
    okResult.messages.filter((item) => item.ruleId === "wgse/no-hardcoded-svelte-text"),
    []
  );
});

test("#2785: lint rejects hard-coded copy in attributes and expressions but not in data", async () => {
  const eslint = new ESLint({ cwd: root });
  const reported = async (code, file) => {
    const [result] = await eslint.lintText(code, { filePath: `${root}src/${file}` });
    return result.messages.filter(({ ruleId }) => ruleId?.startsWith("wgse/no-hardcoded")).map(({ line }) => line);
  };
  const markup = [
    '<script lang="ts">',
    "  let { done = false, count = 0, total = 0 }: { done?: boolean; count?: number; total?: number } = $props();",
    "</script>",
    '<button title="Show more"></button>',
    '<input placeholder="automatic unless specified" />',
    '<p>{done ? "Finished" : "Waiting to start…"}</p>',
    "<p>{`${count} of ${total}`}</p>",
    '<input placeholder="chr1:101-200" />',
    '<option value={done ? "Male" : "Female"}></option>',
    '<kbd>{done ? "Ctrl K" : ""}</kbd>',
  ].join("\n");
  assert.deepEqual(await reported(`${markup}\n`, "components/StateEmpty.svelte"), [4, 5, 6, 6, 7]);

  const script = [
    "export const row = (name: string, error?: Error) => ({",
    '  title: "Paternal line",',
    "  reason: error?.message ?? `No compatible file. Choose ${name}.`,",
    '  status: name === "Not assigned" || ["Home", "End"].includes(name),',
    '  aliases: "Gene page lookup",',
    '  brand: "Living DNA",',
    '  key: "next.shell.open",',
    "});",
    "export function fail(): never {",
    '  throw new Error("Jobs store disposed");',
    "}",
  ].join("\n");
  assert.deepEqual(await reported(`${script}\n`, "json.ts"), [2, 3]);
});
