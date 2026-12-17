const INLINE_SCRIPT_ESCAPE = {
  "<": "\\u003c",
  ">": "\\u003e",
  "&": "\\u0026",
  "\u2028": "\\u2028",
  "\u2029": "\\u2029",
};

export function serializeInlineScriptJson(value) {
  return JSON.stringify(value).replace(/[<>&\u2028\u2029]/g, (char) => INLINE_SCRIPT_ESCAPE[char]);
}

export function injectPreviewFlagsHtml(html, flags) {
  const script = `<script>globalThis.__WGSE_PREVIEW_FLAGS__=${serializeInlineScriptJson(flags)};</script>`;
  return html.includes("<head>") ? html.replace("<head>", () => `<head>${script}`) : `${script}${html}`;
}
