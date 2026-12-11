import js from "@eslint/js";
import { defineConfig } from "eslint/config";
import svelte from "eslint-plugin-svelte";
import ts from "typescript-eslint";
import svelteConfig from "./svelte.config.js";

const projectOptions = { projectService: true, extraFileExtensions: [".svelte"] };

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
    languageOptions: { parserOptions: { ...projectOptions, parser: ts.parser, svelteConfig } },
    rules: { "no-undef": "off" },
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
