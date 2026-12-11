// Resolve only static top-level node:test declarations. Shared setup and
// dynamically named cases cannot provide red-green evidence by themselves.
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";

const ts = createRequire(resolve("package.json"))("typescript");

function testCases(path, source) {
  const file = ts.createSourceFile(path, source, ts.ScriptTarget.Latest, true);
  return file.statements.flatMap((stmt) => {
    if (
      !ts.isExpressionStatement(stmt) ||
      !ts.isCallExpression(stmt.expression)
    )
      return [];
    const call = stmt.expression;
    const callee = call.expression;
    const [name] = call.arguments;
    const isTest = (node) => ts.isIdentifier(node) && node.text === "test";
    if (
      !(
        isTest(callee) ||
        (ts.isPropertyAccessExpression(callee) &&
          isTest(callee.expression) &&
          ["skip", "todo", "only"].includes(callee.name.text))
      ) ||
      !name ||
      !ts.isStringLiteralLike(name)
    )
      return [];
    const site = ts.isPropertyAccessExpression(callee) ? callee.name : call;
    const { line, character } = file.getLineAndCharacterOfPosition(
      site.getStart(file),
    );
    return [
      {
        name: name.text,
        line: line + 1,
        column: character + 1,
        text: call.getText(file),
      },
    ];
  });
}

const changes = JSON.parse(readFileSync(0, "utf8"));
console.log(
  JSON.stringify(
    Object.fromEntries(
      changes.map(({ file, before, after }) => {
        const unchanged = new Set(
          testCases(file, before).map(({ text }) => text),
        );
        const cases = testCases(file, after)
          .filter(({ text }) => !unchanged.has(text))
          .map(({ name, line, column }) => ({ name, line, column }));
        return [file, cases];
      }),
    ),
  ),
);
