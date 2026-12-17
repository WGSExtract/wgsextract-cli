import js from "@eslint/js";
import { defineConfig } from "eslint/config";
import svelte from "eslint-plugin-svelte";
import ts from "typescript-eslint";
import svelteConfig from "./svelte.config.js";

const projectOptions = { projectService: true, extraFileExtensions: [".svelte"] };

const literalExemptElements = new Set(["code", "kbd", "pre", "script", "style"]);

function elementName(node) {
  if (!node || node.type !== "SvelteElement") return undefined;
  return node.name?.type === "SvelteName" ? node.name.name : undefined;
}

function insideExemptElement(node) {
  let cursor = node.parent;
  while (cursor) {
    if (cursor.type === "SvelteStyleElement" || cursor.type === "SvelteScriptElement") return true;
    const tag = elementName(cursor);
    if (tag && literalExemptElements.has(tag)) return true;
    cursor = cursor.parent;
  }
  return false;
}

const wgsePlugin = {
  rules: {
    "no-hardcoded-svelte-text": {
      meta: {
        type: "problem",
        docs: {
          description: "Require user-visible text in Svelte templates to come from the localization catalogue.",
        },
        schema: [],
        messages: {
          hardcoded:
            "Hard-coded text {{text}} in Svelte markup; move user-visible copy into BuiltinStrings and render via message().",
        },
      },
      create(context) {
        return {
          SvelteText(node) {
            if (node.parent?.type === "SvelteAttribute" || insideExemptElement(node)) return;
            const trimmed = String(node.value ?? "").trim();
            if (!trimmed) return;
            // Require at least one lowercase letter so punctuation, numbers, units, and pure uppercase acronyms (e.g. VCF, IBS0, HTTPS) stay allowed.
            if (!/[a-z]/.test(trimmed) || !/[A-Za-z]{2,}/.test(trimmed)) return;
            context.report({
              node,
              messageId: "hardcoded",
              data: { text: JSON.stringify(trimmed.slice(0, 60)) },
            });
          },
        };
      },
    },
  },
};

export default defineConfig([
  { ignores: ["dist/**", "dev-mock/**", "out/**", "node_modules/**"] },
  js.configs.recommended,
  {
    files: ["**/*.ts", "**/*.svelte"],
    extends: [ts.configs.recommendedTypeChecked],
    languageOptions: { parserOptions: projectOptions },
    // Handle a missing value explicitly instead of asserting it away.
    rules: { "@typescript-eslint/no-non-null-assertion": "error" },
  },
  ...svelte.configs.recommended,
  {
    files: ["**/*.svelte", "**/*.svelte.ts"],
    plugins: { wgse: wgsePlugin },
    languageOptions: { parserOptions: { ...projectOptions, parser: ts.parser, svelteConfig } },
    rules: { "no-undef": "off" },
  },
  {
    files: ["src/**/*.svelte"],
    plugins: { wgse: wgsePlugin },
    rules: { "wgse/no-hardcoded-svelte-text": "error" },
  },
  {
    files: ["tests/**/*.test.ts"],
    rules: {
      // Node's test runner observes failures from registered test callbacks.
      "@typescript-eslint/no-floating-promises": [
        "error",
        { allowForKnownSafeCalls: [{ from: "package", name: "test", package: "@types/node" }] },
      ],
    },
  },
  {
    files: ["**/*.mjs"],
    languageOptions: {
      globals: {
        process: "readonly",
        fetch: "readonly",
        URL: "readonly",
        console: "readonly",
        setTimeout: "readonly",
        clearTimeout: "readonly",
        AbortController: "readonly",
      },
    },
  },
  { files: ["tests/*.browser.mjs"], languageOptions: { globals: { document: "readonly" } } },
]);
