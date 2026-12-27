import js from "@eslint/js";
import { defineConfig } from "eslint/config";
import svelte from "eslint-plugin-svelte";
import ts from "typescript-eslint";
import { noHardcodedCopy, noHardcodedSvelteText } from "./scripts/eslint-localization.mjs";
import svelteConfig from "./svelte.config.js";

const projectOptions = { projectService: true, extraFileExtensions: [".svelte"] };

const wgsePlugin = {
  rules: { "no-hardcoded-copy": noHardcodedCopy, "no-hardcoded-svelte-text": noHardcodedSvelteText },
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
    files: ["src/**/*.ts", "src/**/*.svelte"],
    plugins: { wgse: wgsePlugin },
    rules: { "wgse/no-hardcoded-copy": "error" },
  },
  {
    // The bar's own label is for developers; release builds leave the component out.
    files: ["src/components/DevBuildBar.svelte"],
    rules: { "wgse/no-hardcoded-svelte-text": "off" },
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
