import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { ESLint } from "eslint";

const root = fileURLToPath(new URL("..", import.meta.url));

test("lint rejects non-null assertions in Next UI TypeScript", async () => {
  const filePath = `${root}src/json.ts`;
  const configured = new ESLint({ cwd: root });
  const config = await configured.calculateConfigForFile(filePath);
  const syntaxRules = {};
  for (const [name, setting] of Object.entries(config.rules ?? {})) {
    const slash = name.indexOf("/");
    if (slash > 0) {
      const ruleDef = config.plugins?.[name.slice(0, slash)]?.rules?.[name.slice(slash + 1)];
      if (ruleDef?.meta?.docs?.requiresTypeChecking) continue;
    }
    syntaxRules[name] = setting;
  }
  // Resolve the real flat config for an existing project file, then run its syntax rules
  // without booting a full TypeScript projectService across all src/ files.
  const eslint = new ESLint({
    cwd: root,
    overrideConfigFile: true,
    overrideConfig: {
      files: ["**/*.ts"],
      languageOptions: {
        ...config.languageOptions,
        parserOptions: {
          ...config.languageOptions?.parserOptions,
          projectService: false,
          project: false,
        },
      },
      plugins: config.plugins,
      rules: syntaxRules,
    },
  });
  const code = "export function first(values: string[] | undefined): string {\n  return values![0];\n}\n";
  const [result] = await eslint.lintText(code, { filePath });
  const rules = result.messages.map((message) => message.ruleId);
  assert.deepEqual(rules, ["@typescript-eslint/no-non-null-assertion"]);
  assert.equal(result.errorCount, 1);
});
