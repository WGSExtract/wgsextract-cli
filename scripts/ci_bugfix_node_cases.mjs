// Resolve only static top-level node:test declarations. Shared setup and
// dynamically named cases cannot provide red-green evidence by themselves.
// Compare type-erased, AST-normalized executable bodies and options across all
// affected New UI test files so renames, cross-file moves, title-only edits
// (including literal descendant t.test titles), type-only edits, quote changes,
// comments and formatting trivia cannot qualify an unchanged test as new.
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";

const ts = createRequire(resolve("package.json"))("typescript");
const printer = ts.createPrinter({
  removeComments: true,
  newLine: ts.NewLineKind.LineFeed,
});

function collectBoundNames(name, out) {
  if (!name) return;
  if (ts.isIdentifier(name)) {
    out.add(name.text);
  } else if (ts.isObjectBindingPattern(name) || ts.isArrayBindingPattern(name)) {
    for (const element of name.elements) {
      if (ts.isBindingElement(element)) collectBoundNames(element.name, out);
    }
  }
}

function blockDeclaredNames(block) {
  const names = new Set();
  for (const stmt of block.statements) {
    if (ts.isVariableStatement(stmt)) {
      for (const decl of stmt.declarationList.declarations) {
        collectBoundNames(decl.name, names);
      }
    } else if (
      (ts.isFunctionDeclaration(stmt) || ts.isClassDeclaration(stmt)) &&
      stmt.name
    ) {
      names.add(stmt.name.text);
    }
  }
  return names;
}

function withoutNames(contextNames, shadowed) {
  if (contextNames.size === 0 || shadowed.size === 0) return contextNames;
  let next = null;
  for (const name of shadowed) {
    if (contextNames.has(name)) {
      if (!next) next = new Set(contextNames);
      next.delete(name);
    }
  }
  return next ?? contextNames;
}

function findTestCallback(args) {
  if (args.length === 0) return null;
  const last = args[args.length - 1];
  return ts.isArrowFunction(last) || ts.isFunctionExpression(last) ? last : null;
}

function contextNamesForTestCallback(fn, outerContextNames) {
  const shadowed = new Set();
  if (ts.isFunctionExpression(fn) && fn.name) shadowed.add(fn.name.text);
  for (let i = 1; i < fn.parameters.length; i++) {
    collectBoundNames(fn.parameters[i].name, shadowed);
  }
  const next = new Set(withoutNames(outerContextNames, shadowed));
  const firstParam = fn.parameters[0];
  if (firstParam) {
    if (ts.isIdentifier(firstParam.name)) {
      next.add(firstParam.name.text);
    } else {
      const bound = new Set();
      collectBoundNames(firstParam.name, bound);
      for (const name of bound) next.delete(name);
    }
  }
  return next;
}

function contextNamesForRegularFunction(fn, outerContextNames) {
  const shadowed = new Set();
  if (
    (ts.isFunctionExpression(fn) || ts.isFunctionDeclaration(fn)) &&
    fn.name
  ) {
    shadowed.add(fn.name.text);
  }
  for (const param of fn.parameters) {
    collectBoundNames(param.name, shadowed);
  }
  return withoutNames(outerContextNames, shadowed);
}

function eraseTypes(rawCall) {
  const { outputText } = ts.transpileModule(`${rawCall};`, {
    fileName: "case.ts",
    compilerOptions: {
      target: ts.ScriptTarget.ESNext,
      module: ts.ModuleKind.ESNext,
      jsx: ts.JsxEmit.Preserve,
      removeComments: true,
    },
  });
  const erased = ts.createSourceFile(
    "case.js",
    outputText,
    ts.ScriptTarget.Latest,
    true,
  );
  for (const stmt of erased.statements) {
    if (
      ts.isExpressionStatement(stmt) &&
      ts.isCallExpression(stmt.expression)
    ) {
      return stmt.expression;
    }
  }
  return null;
}

function normalizeCall(source, file, originalCall) {
  const call =
    eraseTypes(source.slice(originalCall.getStart(file), originalCall.getEnd())) ??
    originalCall;

  const strip = (ctx) => {
    const f = ctx.factory;
    const list = (arr) => f.createNodeArray([...arr], false);

    const visitFunction = (node, bodyContextNames) => {
      const params = list(
        node.parameters.map((param) => visitWith(param, bodyContextNames)),
      );
      const body = node.body ? visitWith(node.body, bodyContextNames) : undefined;
      if (ts.isArrowFunction(node)) {
        return f.createArrowFunction(
          node.modifiers,
          undefined,
          params,
          undefined,
          node.equalsGreaterThanToken,
          body,
        );
      }
      if (ts.isFunctionExpression(node)) {
        return f.createFunctionExpression(
          node.modifiers,
          node.asteriskToken,
          node.name,
          undefined,
          params,
          undefined,
          body,
        );
      }
      if (ts.isFunctionDeclaration(node)) {
        return f.createFunctionDeclaration(
          node.modifiers,
          node.asteriskToken,
          node.name,
          undefined,
          params,
          undefined,
          body,
        );
      }
      return ts.visitEachChild(
        node,
        (child) => visitWith(child, bodyContextNames),
        ctx,
      );
    };

    const rebuildCall = (node, expression, args) => {
      const questionDotToken = node.questionDotToken
        ? f.createToken(ts.SyntaxKind.QuestionDotToken)
        : undefined;
      return ts.isCallChain(node)
        ? f.createCallChain(expression, questionDotToken, undefined, list(args))
        : f.createCallExpression(expression, undefined, list(args));
    };

    const visitTestCall = (node, contextNames, replaceLiteralTitle) => {
      const callback = findTestCallback(node.arguments);
      const expression = visitWith(node.expression, contextNames);
      const args = node.arguments.map((arg, index) => {
        if (
          index === 0 &&
          (replaceLiteralTitle === "always" ||
            (replaceLiteralTitle === "literal" && ts.isStringLiteralLike(arg)))
        ) {
          return f.createStringLiteral("", false);
        }
        if (arg === callback) {
          return visitFunction(
            arg,
            contextNamesForTestCallback(arg, contextNames),
          );
        }
        return visitWith(arg, contextNames);
      });
      return rebuildCall(node, expression, args);
    };

    const visitWith = (node, contextNames) => {
      const tagged = node.parent && ts.isTaggedTemplateExpression(node.parent);
      if (node === call) {
        return visitTestCall(node, contextNames, "always");
      }
      if (
        ts.isCallExpression(node) &&
        ts.isPropertyAccessExpression(node.expression) &&
        node.expression.name.text === "test" &&
        ts.isIdentifier(node.expression.expression) &&
        contextNames.has(node.expression.expression.text)
      ) {
        return visitTestCall(node, contextNames, "literal");
      }
      if (
        ts.isArrowFunction(node) ||
        ts.isFunctionExpression(node) ||
        ts.isFunctionDeclaration(node) ||
        ts.isMethodDeclaration(node) ||
        ts.isGetAccessorDeclaration(node) ||
        ts.isSetAccessorDeclaration(node) ||
        ts.isConstructorDeclaration(node)
      ) {
        return visitFunction(
          node,
          contextNamesForRegularFunction(node, contextNames),
        );
      }
      if (ts.isBlock(node)) {
        const blockCtx = withoutNames(contextNames, blockDeclaredNames(node));
        const statements = node.statements
          .filter((stmt) => !ts.isEmptyStatement(stmt))
          .map((stmt) => visitWith(stmt, blockCtx));
        return f.createBlock(list(statements), false);
      }
      if (
        (ts.isForStatement(node) ||
          ts.isForInStatement(node) ||
          ts.isForOfStatement(node)) &&
        node.initializer &&
        ts.isVariableDeclarationList(node.initializer)
      ) {
        const shadowed = new Set();
        for (const decl of node.initializer.declarations) {
          collectBoundNames(decl.name, shadowed);
        }
        const loopCtx = withoutNames(contextNames, shadowed);
        node = ts.visitEachChild(node, (child) => visitWith(child, loopCtx), ctx);
        return ts.setEmitFlags(
          ts.setTextRange(node, { pos: -1, end: -1 }),
          ts.EmitFlags.NoComments,
        );
      }
      if (ts.isCatchClause(node) && node.variableDeclaration) {
        const shadowed = new Set();
        collectBoundNames(node.variableDeclaration.name, shadowed);
        const catchCtx = withoutNames(contextNames, shadowed);
        node = ts.visitEachChild(node, (child) => visitWith(child, catchCtx), ctx);
        return ts.setEmitFlags(
          ts.setTextRange(node, { pos: -1, end: -1 }),
          ts.EmitFlags.NoComments,
        );
      }

      node = ts.visitEachChild(
        node,
        (child) => visitWith(child, contextNames),
        ctx,
      );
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
      if (ts.isCallExpression(node)) {
        return rebuildCall(node, node.expression, node.arguments);
      }
      if (ts.isNewExpression(node)) {
        return f.createNewExpression(
          node.expression,
          undefined,
          node.arguments ? list(node.arguments) : undefined,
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

    return (root) => ts.visitNode(root, (node) => visitWith(node, new Set()));
  };

  const wrapper = ts.factory.createSourceFile(
    [ts.factory.createExpressionStatement(call)],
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
        signature: normalizeCall(source, file, call),
      },
    ];
  });
}

function addCount(map, key) {
  map.set(key, (map.get(key) ?? 0) + 1);
}

function takeCount(map, key) {
  const remaining = map.get(key) ?? 0;
  if (remaining <= 0) return false;
  if (remaining === 1) map.delete(key);
  else map.set(key, remaining - 1);
  return true;
}

const changes = JSON.parse(readFileSync(0, "utf8"));
const unmatchedRemovals = new Map();
const unmatchedAdditionsByFile = [];

for (const { file, before, after } of changes) {
  const beforeAvailable = testCases(file, before).map((entry) => ({
    ...entry,
    used: false,
  }));
  const afterCases =
    after !== null && after !== undefined ? testCases(file, after) : [];

  // Match retained cases at their original file first so a kept case in one
  // file cannot suppress a genuinely new same-body case in another file.
  const remainingAfter = [];
  for (const entry of afterCases) {
    const match = beforeAvailable.find(
      (prior) =>
        !prior.used &&
        prior.signature === entry.signature &&
        prior.name === entry.name,
    );
    if (match) match.used = true;
    else remainingAfter.push(entry);
  }
  const unmatchedAfter = [];
  for (const entry of remainingAfter) {
    const match = beforeAvailable.find(
      (prior) => !prior.used && prior.signature === entry.signature,
    );
    if (match) match.used = true;
    else unmatchedAfter.push(entry);
  }
  for (const prior of beforeAvailable) {
    if (!prior.used) addCount(unmatchedRemovals, prior.signature);
  }
  if (after !== null && after !== undefined) {
    unmatchedAdditionsByFile.push([file, unmatchedAfter]);
  }
}

// Match unmatched additions one-to-one against unmatched removals for moves/renames.
const result = {};
for (const [file, additions] of unmatchedAdditionsByFile) {
  result[file] = additions
    .filter(({ signature }) => !takeCount(unmatchedRemovals, signature))
    .map(({ name, line, column }) => ({ name, line, column }));
}
console.log(JSON.stringify(result));
