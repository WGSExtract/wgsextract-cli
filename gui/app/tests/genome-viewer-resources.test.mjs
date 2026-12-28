import assert from "node:assert/strict";
import test from "node:test";
import { viewerResourcePill } from "../dist/web/src/client/genome-viewer-resources.js";

test("#3159 scoped missing resources are localized noninteractive notices", () => {
  const notice = "dbSNP n’est pas installé. Ouvrez Données de référence.";
  const html = viewerResourcePill("dbsnp", "hg38", "dbSNP rsIDs", false, notice, "Non installé");
  assert.doesNotMatch(html, /button|data-viewer-install|Click this/);
  assert.match(html, /<span/);
  assert.ok(html.includes(notice));
  const fallback = viewerResourcePill("dbsnp", "hg38", "dbSNP rsIDs", false, "", "Non installé");
  assert.match(fallback, /dbSNP rsIDs: Non installé/);
  assert.match(viewerResourcePill("dbsnp", "hg38", "dbSNP rsIDs", false, notice), /data-viewer-install="dbsnp"/);
});
