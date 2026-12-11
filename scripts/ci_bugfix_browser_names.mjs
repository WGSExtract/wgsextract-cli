// Read static, top-level node:test names; fall back to the file when edits
// touch shared code or tests whose names cannot be determined statically.
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";

const ts = createRequire(resolve("package.json"))("typescript");

function testSpans(source) {
  const file = ts.createSourceFile(
    "suite.mjs",
    source,
    ts.ScriptTarget.Latest,
    true,
  );
  return file.statements.flatMap((stmt) => {
    if (
      !ts.isExpressionStatement(stmt) ||
      !ts.isCallExpression(stmt.expression)
    )
      return [];
    const call = stmt.expression;
    const [name] = call.arguments;
    if (
      !ts.isIdentifier(call.expression) ||
      call.expression.text !== "test" ||
      !name ||
      !ts.isStringLiteralLike(name)
    )
      return [];
    const start =
      file.getLineAndCharacterOfPosition(stmt.getStart(file)).line + 1;
    const end = file.getLineAndCharacterOfPosition(stmt.getEnd()).line + 1;
    return [{ name: name.text, start, end }];
  });
}

function touchedNames(source, spans, lines) {
  const sourceLines = source.split(/\r?\n/);
  const names = new Set();
  for (const line of lines) {
    const hits = spans.filter(({ start, end }) => start <= line && line <= end);
    if (!hits.length && sourceLines[line - 1]?.trim()) return null;
    for (const { name } of hits) names.add(name);
  }
  return names;
}

const changes = JSON.parse(readFileSync(0, "utf8"));
console.log(
  JSON.stringify(
    Object.fromEntries(
      changes.map(({ file, before, after, removed, added }) => {
        const spans = testSpans(after);
        const prior = touchedNames(before, testSpans(before), removed);
        const current = touchedNames(after, spans, added);
        if (!prior || !current) return [file, null];
        const names = [...new Set([...prior, ...current])].filter((name) =>
          spans.some((span) => span.name === name),
        );
        return [
          file,
          names.length
            ? `^(?:${names.map((name) => RegExp.escape(name)).join("|")})$`
            : null,
        ];
      }),
    ),
  ),
);
