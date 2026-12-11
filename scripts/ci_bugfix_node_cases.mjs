// Resolve only static top-level node:test declarations. Shared setup and
// dynamically named cases cannot provide red-green evidence by themselves.
// Compare normalized executable bodies and options across all affected New UI
// test files so renames, cross-file moves, title-only edits, quote changes,
// comments and formatting trivia cannot qualify an unchanged test as new.
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";

const ts = createRequire(resolve("package.json"))("typescript");
const printer = ts.createPrinter({
  removeComments: true,
  newLine: ts.NewLineKind.LineFeed,
});

function normalizeCall(call) {
  const strip = (ctx) => {
    const f = ctx.factory;
    const list = (arr) => f.createNodeArray([...arr], false);
    const visit = (node) => {
      const tagged = node.parent && ts.isTaggedTemplateExpression(node.parent);
      node = ts.visitEachChild(node, visit, ctx);
      if (ts.isStringLiteral(node)) {
        return f.createStringLiteral(node.text, false);
      }
      if (ts.isNoSubstitutionTemplateLiteral(node) && !tagged) {
        return f.createStringLiteral(node.text, false);
      }
      if (ts.isNumericLiteral(node)) {
        return f.createNumericLiteral(node.text);
      }
      if (ts.isObjectLiteralExpression(node)) {
        return f.createObjectLiteralExpression(list(node.properties), false);
      }
      if (ts.isArrayLiteralExpression(node)) {
        return f.createArrayLiteralExpression(list(node.elements), false);
      }
      if (ts.isBlock(node)) {
        return f.createBlock(
          list(node.statements.filter((stmt) => !ts.isEmptyStatement(stmt))),
          false,
        );
      }
      if (ts.isCallExpression(node)) {
        return f.createCallExpression(
          node.expression,
          node.typeArguments ? list(node.typeArguments) : undefined,
          list(node.arguments),
        );
      }
      if (ts.isNewExpression(node)) {
        return f.createNewExpression(
          node.expression,
          node.typeArguments ? list(node.typeArguments) : undefined,
          node.arguments ? list(node.arguments) : undefined,
        );
      }
      if (ts.isArrowFunction(node)) {
        return f.createArrowFunction(
          node.modifiers,
          node.typeParameters ? list(node.typeParameters) : undefined,
          list(node.parameters),
          node.type,
          node.equalsGreaterThanToken,
          node.body,
        );
      }
      if (ts.isFunctionExpression(node)) {
        return f.createFunctionExpression(
          node.modifiers,
          node.asteriskToken,
          node.name,
          node.typeParameters ? list(node.typeParameters) : undefined,
          list(node.parameters),
          node.type,
          node.body,
        );
      }
      if (ts.isFunctionDeclaration(node)) {
        return f.createFunctionDeclaration(
          node.modifiers,
          node.asteriskToken,
          node.name,
          node.typeParameters ? list(node.typeParameters) : undefined,
          list(node.parameters),
          node.type,
          node.body,
        );
      }
      if (ts.isObjectBindingPattern(node)) {
        return f.createObjectBindingPattern(list(node.elements));
      }
      if (ts.isArrayBindingPattern(node)) {
        return f.createArrayBindingPattern(list(node.elements));
      }
      return ts.setEmitFlags(
        ts.setTextRange(node, { pos: -1, end: -1 }),
        ts.EmitFlags.NoComments,
      );
    };
    return (root) => ts.visitNode(root, visit);
  };

  // Replace the title argument with a fixed placeholder so title-only edits do
  // not change the signature while callee modifiers, options and bodies do.
  const synthetic = ts.factory.createCallExpression(
    call.expression,
    call.typeArguments,
    [ts.factory.createStringLiteral("", false), ...call.arguments.slice(1)],
  );
  const wrapper = ts.factory.createSourceFile(
    [ts.factory.createExpressionStatement(synthetic)],
    ts.factory.createToken(ts.SyntaxKind.EndOfFileToken),
    ts.NodeFlags.None,
  );
  const result = ts.transform(wrapper, [strip]);
  const output = printer.printFile(result.transformed[0]);
  result.dispose();
  return output;
}

function testCases(path, source) {
  if (!source) return [];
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
        signature: normalizeCall(call),
      },
    ];
  });
}

const changes = JSON.parse(readFileSync(0, "utf8"));
const unchanged = new Set(
  changes.flatMap(({ file, before }) =>
    testCases(file, before).map(({ signature }) => signature),
  ),
);
console.log(
  JSON.stringify(
    Object.fromEntries(
      changes
        .filter(({ after }) => after !== null && after !== undefined)
        .map(({ file, after }) => {
          const cases = testCases(file, after)
            .filter(({ signature }) => !unchanged.has(signature))
            .map(({ name, line, column }) => ({ name, line, column }));
          return [file, cases];
        }),
    ),
  ),
);
