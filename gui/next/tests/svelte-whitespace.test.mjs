import assert from "node:assert/strict";
import { globSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { parse } from "svelte/compiler";

function tightText(node) {
  if (node?.type === "Text") return /\S$/.test(node.data);
  if (node?.type !== "ExpressionTag") return false;
  const expression = node.expression;
  if (expression.type === "Literal" && typeof expression.value === "string") return /\S$/.test(expression.value);
  if (expression.type === "TemplateLiteral") {
    const suffix = expression.quasis.at(-1).value.cooked;
    return suffix ? /\S$/.test(suffix) : expression.expressions.length > 0;
  }
  return true;
}

const MIDDOT_OR_ENTITY = /·|&(?:middot|centerdot|#0*183|#x0*b7);?/i;
const IF_BLOCK_START = /\{\s*#if\b/;

function gluedMiddots(source) {
  if (!MIDDOT_OR_ENTITY.test(source) || !IF_BLOCK_START.test(source)) return [];
  const { fragment, options } = parse(source, { modern: true });
  if (options?.preserveWhitespace) return [];
  const offsets = [];

  function checkBranches({ consequent, alternate }) {
    for (const branch of [consequent, alternate]) {
      const first = branch?.nodes.find((child) => child.type !== "Comment");
      if (first?.type === "IfBlock") checkBranches(first);
      if (first?.type === "Text" && /^[ \t\r\n]+·(?=\s|$)/.test(first.data)) offsets.push(first.start);
    }
  }

  function visit(node) {
    if (!node || typeof node !== "object") return;
    if (node.type === "RegularElement" && (node.name === "pre" || node.name === "textarea")) return;
    if (node.type === "Fragment") {
      // Svelte trims branch-leading whitespace, but retains a space between siblings.
      const children = node.nodes.filter((child) => child.type !== "Comment");
      for (const [index, child] of children.entries()) {
        if (child.type === "IfBlock" && tightText(children[index - 1])) checkBranches(child);
      }
    }
    for (const child of Object.values(node)) visit(child);
  }

  visit(fragment);
  return offsets.map((offset) => source.slice(0, offset).split("\n").length);
}

test("#1993: middot guard distinguishes trimmed branches from spaces that survive rendering", () => {
  assert.deepEqual(
    gluedMiddots(`
    <p>{label}{#if path} · {path}{/if}</p>
    <p>Output{#if path}{path}{:else if loading} · Loading{:else} · Unknown{/if}</p>
    <p>{label}{#if ready}{#if path} · {path}{:else} · Unknown{/if}{/if}</p>
  `),
    [2, 3, 3, 4, 4]
  );
  assert.deepEqual(
    gluedMiddots(`
    <!-- title{#if path} · ignored{/if} -->
    <p>{label}{#if path}{\` · \${path}\`}{/if}</p>
    <p>{label} {#if path} · {path}{/if}</p>
    <p>{label}{" "}{#if path} · {path}{/if}</p>
    <p>{label}{#if path}&nbsp;· {path}{/if}</p>
    <p>{#if path} · Standalone label{/if}</p>
    <pre>{label}{#if path} · {path}{/if}</pre>
  `),
    []
  );
});

test("#1993: conditional middot separators stay spaced in Next templates", () => {
  const root = fileURLToPath(new URL("../src/", import.meta.url));
  const defects = globSync("**/*.svelte", { cwd: root })
    .sort()
    .flatMap((file) => gluedMiddots(readFileSync(join(root, file), "utf8")).map((line) => `${file}:${line}`));
  assert.equal(
    defects.join("\n"),
    "",
    "Put the separator and leading space inside a Svelte expression, e.g. {` · ${value}`}."
  );
});
