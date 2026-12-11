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
