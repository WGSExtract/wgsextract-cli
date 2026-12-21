import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { rewriteAppLinks, siteHref } from "../src/routes/learn/site-links.ts";
import { toolTaskHref } from "../src/tasks/routes.ts";
import { lessons } from "../src/routes/learn/content/lessons.ts";
import { siteLearnLink } from "../src/routes/learn/site-mode.ts";

const root = fileURLToPath(new URL("..", import.meta.url));
const options = { siteRoot: "../", desktopOnly: "in the desktop app" };

test("siteHref maps Learn routes to website pages and anchors", () => {
  assert.equal(siteHref("/next/learn", "../"), "index.html");
  assert.equal(siteHref("/next/learn/dna", "../"), "dna.html");
  assert.equal(siteHref("/next/learn/variants/missing", "../"), "variants.html#missing");
  assert.equal(siteHref("/next/learn/glossary", "../"), "glossary.html");
  assert.equal(siteHref("/next/learn/glossary/bam", "../"), "glossary.html#term-bam");
  assert.equal(siteHref(toolTaskHref("relatedness"), "../"), "../docs/relate.html");
  assert.equal(siteHref(toolTaskHref("coverage"), "../"), undefined);
});

test("siteLearnLink maps only Learn hrefs, for the glossary after hydration", () => {
  assert.equal(siteLearnLink("/next/learn/sequencing/quality"), "sequencing.html#quality");
  assert.equal(siteLearnLink("/next/learn/glossary/bam"), "glossary.html#term-bam");
  assert.equal(siteLearnLink(toolTaskHref("coverage")), undefined);
});

test("rewriteAppLinks keeps website links and names app-only tasks as desktop app text", () => {
  const html =
    `<a class="v2-link" href="${toolTaskHref("coverage").replaceAll("&", "&amp;")}">Detailed Coverage</a> and ` +
    `<a class="v2-link" href="/next/learn/files/bam">BAM</a> and <a href="https://h600.org/">wiki</a>`;
  assert.equal(
    rewriteAppLinks(html, options),
    '<span class="learn-desktop-only">Detailed Coverage (in the desktop app)</span> and ' +
      '<a class="v2-link" href="files.html#bam">BAM</a> and <a href="https://h600.org/">wiki</a>'
  );
});

test("build-learn-site renders every lesson from the app components with no app-only links", () => {
  const dir = mkdtempSync(path.join(tmpdir(), "learn-site-"));
  try {
    const output = path.join(dir, "learn.json");
    execFileSync(process.execPath, ["scripts/build-learn-site.mjs", output], { cwd: root, stdio: "pipe" });
    const { pages } = JSON.parse(readFileSync(output, "utf8")) as {
      pages: { path: string; title: string; body: string; css: string[]; scripts: string[] }[];
    };
    assert.deepEqual(
      pages.map((page) => page.path),
      ["index.html", ...lessons.map((lesson) => `${lesson.id}.html`), "glossary.html"]
    );
    for (const page of pages) {
      assert.doesNotMatch(page.body, /href="\/(?:next|classic)\b/, `${page.path} links into the app`);
      assert.doesNotMatch(page.body, /<button[^>]*learn-external/, `${page.path} keeps the app's link button`);
      // The glossary's components have no scoped styles; it uses the Learn stylesheet only.
      if (page.path !== "glossary.html") assert.ok(page.css.length > 0, `${page.path} has component styles`);
    }
    // #2907 A9: app-only heading rules must not change the published Learn markup.
    for (const page of pages.filter((page) => page.path !== "glossary.html")) {
      assert.equal((page.body.match(/<header class="v2-head">/g) ?? []).length, 1, page.path);
      assert.equal((page.body.match(/class="v2-head__text"/g) ?? []).length, 1, page.path);
      assert.equal((page.body.match(/class="v2-head__sub"/g) ?? []).length, 1, page.path);
      assert.equal((page.body.match(/class="heading"/g) ?? []).length, 0, page.path);
    }
    const dna = pages.find((page) => page.path === "dna.html");
    assert.match(dna?.body ?? "", /<a class="term-link[^"]*" href="glossary\.html#term-[a-z0-9-]+" title="[^"]+"/);
    const islands = Object.fromEntries(pages.map((page) => [page.path, page.scripts]));
    assert.deepEqual(Object.fromEntries(Object.entries(islands).filter(([, scripts]) => scripts.length)), {
      "sequencing.html": ["learn-coverage-breadth.js"],
      "variants.html": ["learn-allele-genotype.js", "learn-genotype-support.js", "learn-sequence-change.js"],
      "glossary.html": ["learn-glossary.js"],
    });
    const sequencing = pages.find((page) => page.path === "sequencing.html")?.body ?? "";
    assert.match(
      sequencing,
      /<div class="learn-island" data-learn-island="coverage-breadth"><!--\[--><figure class="v2-diagram" data-diagram="coverage-breadth">/
    );
    const data = /<script type="application\/json" data-learn-island-data="coverage-breadth">(.*?)<\/script>/.exec(
      sequencing
    );
    const { strings } = JSON.parse(data?.[1] ?? "{}") as { strings: Record<string, string> };
    assert.ok(strings["next.ui.learn.coverage.exome-description"], "inlines the strings of every preset");
    assert.ok(Object.keys(strings).every((key) => key.startsWith("next.ui.learn.coverage.")));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
