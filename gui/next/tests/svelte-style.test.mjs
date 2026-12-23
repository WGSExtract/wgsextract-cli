import assert from "node:assert/strict";
import { globSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { parse } from "svelte/compiler";

function unscopedSelectors(source) {
  const defects = [];
  function visit(node) {
    if (!node || typeof node !== "object") return;
    if (node.type === "RegularElement" && node.name === "style") {
      // The compiler scopes its stylesheet, but emits nested <style> as an HTML element.
      const rawStyle = source.slice(node.start, node.end);
      function checkRules(rules) {
        for (const rule of rules) {
          if (rule.type === "Atrule" && /(?:^|-)keyframes$/.test(rule.name)) continue;
          if (rule.type === "Rule") {
            for (const selector of rule.prelude.children) {
              if (selector.children.every((part) => part.selectors.every((item) => item.type === "TypeSelector"))) {
                defects.push(rawStyle.slice(selector.start, selector.end));
              }
            }
          }
          if (rule.block) checkRules(rule.block.children);
        }
      }
      checkRules(parse(rawStyle, { modern: true }).css.children);
      return;
    }
    for (const child of Object.values(node)) visit(child);
  }
  visit(parse(source, { modern: true }).fragment);
  return defects;
}

test("#3037: nested styles leak element selectors, including descendant selectors", () => {
  assert.deepEqual(
    unscopedSelectors(`
      <style>section p { margin: 0; }</style>
      <section>
        <style>
          p, div p, .panel p { margin: 0; }
          @media (width > 800px) { span > em { margin: 0; } }
          @keyframes fade { from { opacity: 0; } to { opacity: 1; } }
        </style>
      </section>
    `),
    ["p", "div p", "span > em"]
  );
});

test("#3037: Next components do not emit unscoped element selectors", () => {
  const root = fileURLToPath(new URL("../src/", import.meta.url));
  const defects = globSync("**/*.svelte", { cwd: root })
    .sort()
    .flatMap((file) =>
      unscopedSelectors(readFileSync(join(root, file), "utf8")).map((selector) => `${file}: ${selector}`)
    );
  assert.deepEqual(defects, [], "Move element-only rules into a component-level <style>.");
});
