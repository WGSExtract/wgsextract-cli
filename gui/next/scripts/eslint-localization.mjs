const exemptElements = new Set(["code", "kbd", "pre", "script", "style"]);
const copyAttributes = new Set([
  "alt",
  "aria-description",
  "aria-label",
  "aria-roledescription",
  "placeholder",
  "title",
]);
// Search synonyms, publisher and brand names, and stored values that other code compares.
const dataProperties = new Set(["aliases", "literalLabel", "source", "value", "vendorLabel"]);
// setupLabel (imported as label in settings/strings.ts) takes the English fallback for older bundles.
const dataCalls = new Set(["Symbol", "abortError", "label", "setupLabel"]);
const lookupMethods = new Set(["endsWith", "get", "has", "includes", "indexOf", "startsWith"]);
const properNames = [
  "Complete Genomics",
  "Delly",
  "Deutsch",
  "Element",
  "English",
  "Family Finder",
  "Illumina",
  "Ion Torrent",
  "Living DNA",
  "Oxford Nanopore Technologies",
  "Sniffles",
  "Ultima",
];

function elementName(node) {
  if (!node || node.type !== "SvelteElement") return undefined;
  return node.name?.type === "SvelteName" ? node.name.name : undefined;
}

function insideExemptElement(node) {
  for (let cursor = node.parent; cursor; cursor = cursor.parent) {
    if (cursor.type === "SvelteStyleElement" || cursor.type === "SvelteScriptElement") return true;
    const tag = elementName(cursor);
    if (tag && exemptElements.has(tag)) return true;
  }
  return false;
}

/** Punctuation, numbers, units and all-capital acronyms (VCF, IBS0, HTTPS) are not copy. */
const hasWord = (text) => /[a-z]/.test(text) && /[A-Za-z]{2,}/.test(text);

/** A plain capitalised word or phrase, unlike an identifier, key, path or CamelCase product name. */
const startsLikeCopy = (text) =>
  /^[A-Z][a-z’']+(?=$|[\s:,…!?-]|\.(?:$|\s))/.test(text) ||
  /^[A-Z][\w’'/-]*,? (?:\S+ )*?[a-z]{3,}(?=$|[\s),.;:…!?])/.test(text);

/** A word between interpolated values, as in `${count} of ${total}` or `${size} needed`. */
const joinsWithWords = (text) => /…\s(?:[^…]*\s)?(?:at|in|of|on|to|[a-z]{3,})(?=$|[\s,.;:!?])/.test(text);

const isProperName = (text) =>
  properNames.some((name) => text === name || text === `${name} …` || text.startsWith(`${name} (`));

function literalText(node) {
  if (node.type === "Literal") return typeof node.value === "string" ? node.value : undefined;
  return node.quasis.map(({ value }) => value.cooked ?? value.raw).join("…");
}

const preview = (text) => JSON.stringify(text.length > 60 ? `${text.slice(0, 59)}…` : text);

const propertyName = ({ key }) => (key.type === "Identifier" ? key.name : String(key.value));

/** Text that is compared, thrown, used as a key or stored as data never reaches the screen as this literal. */
function isData(node) {
  let child = node;
  for (let parent = node.parent; parent; child = parent, parent = parent.parent) {
    switch (parent.type) {
      case "ArrayExpression":
      case "LogicalExpression":
      case "ObjectExpression":
      case "SvelteMustacheTag":
      case "TemplateLiteral":
      case "TSAsExpression":
        break;
      case "ConditionalExpression":
        if (child === parent.test) return true;
        break;
      case "BinaryExpression":
        if (parent.operator !== "+") return true;
        break;
      case "Property":
        if (child === parent.key || dataProperties.has(propertyName(parent))) return true;
        break;
      case "MemberExpression":
        return child === parent.property || lookupMethods.has(parent.property.name);
      case "NewExpression":
        return parent.callee.type === "Identifier" && /(?:Error|Exception)$/.test(parent.callee.name);
      case "CallExpression": {
        const { callee } = parent;
        if (callee.type === "Super") return true;
        if (callee.type === "Identifier") return dataCalls.has(callee.name);
        return (
          callee.type === "MemberExpression" &&
          (callee.object.name === "console" || lookupMethods.has(callee.property.name))
        );
      }
      case "SvelteAttribute":
        return dataProperties.has(parent.key.name);
      case "SvelteText":
        return true;
      default:
        return /^(?:Import|Export.*From|SvelteDirective|SvelteStyleDirective|SwitchCase|TSLiteralType)/.test(
          parent.type
        );
    }
  }
  return false;
}

export const noHardcodedSvelteText = {
  meta: {
    type: "problem",
    docs: { description: "Require user-visible text in Svelte templates to come from the localization catalogue." },
    schema: [],
    messages: {
      hardcoded:
        "Hard-coded text {{text}} in Svelte markup; move user-visible copy into BuiltinStrings and render via message().",
    },
  },
  create(context) {
    const report = (node, text) => context.report({ node, messageId: "hardcoded", data: { text: preview(text) } });
    return {
      SvelteText(node) {
        if (node.parent?.type === "SvelteAttribute" || insideExemptElement(node)) return;
        const text = String(node.value ?? "").trim();
        if (hasWord(text)) report(node, text);
      },
      SvelteAttribute(node) {
        if (!copyAttributes.has(node.key.name)) return;
        for (const part of node.value) {
          if (part.type !== "SvelteLiteral") continue;
          const text = part.value.trim();
          // A single lower-case token is an example value, such as a sample name or a region.
          if (startsLikeCopy(text) || (/\s/.test(text) && hasWord(text))) report(part, text);
        }
      },
    };
  },
};

export const noHardcodedCopy = {
  meta: {
    type: "problem",
    docs: { description: "Require user-visible text in expressions to come from the localization catalogue." },
    schema: [],
    messages: {
      hardcoded:
        "Hard-coded copy {{text}}; move user-visible text into BuiltinStrings and read it with message(). If nobody sees it, disable this rule on the line and say why.",
    },
  },
  create(context) {
    const check = (node) => {
      const text = literalText(node)?.trim();
      if (!text || isProperName(text)) return;
      if (!startsLikeCopy(text) && !(node.type === "TemplateLiteral" && joinsWithWords(text))) return;
      if (isData(node) || insideExemptElement(node)) return;
      context.report({ node, messageId: "hardcoded", data: { text: preview(text) } });
    };
    return { Literal: check, TemplateLiteral: check };
  },
};
