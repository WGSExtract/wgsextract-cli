import assert from "node:assert/strict";
import test from "node:test";
import {
  entitySlug,
  extractSuffix,
  fileSlug,
  findBySlug,
  idSuffix,
  isShortJobSlug,
  personSlug,
  resolveJobId,
  shortJobId,
  slugifyName,
} from "../src/slugs.ts";
import {
  fileLinkSlug,
  isInternalNextHref,
  parseRoute,
  personLinkSlug,
  routeFromLocation,
  routeHref,
  setUseNamesInLinks,
  syncRouteEntities,
  useNamesInLinks,
} from "../src/router.ts";

test("#2190: idSuffix derives stable 6-char base36 suffixes for hex hashes, UUIDs and short IDs", () => {
  const hash = "0652636882e74a1b9c5c2e2037aabb070652636882e74a1b9c5c2e2037aabb07";
  const uuid = "06526368-82e7-4a1b-9c5c-2e2037aabb07";
  const suffix = idSuffix(hash);
  assert.match(suffix, /^[0-9a-z]{6}$/);
  assert.equal(idSuffix(uuid), suffix);
  assert.equal(idSuffix(hash), suffix);
  assert.match(idSuffix("reginald"), /^[0-9a-z]{6}$/);
  assert.notEqual(idSuffix("reginald"), idSuffix("helen"));
  assert.equal(idSuffix("reginald").includes("reginald"), false);
});

test("#2190: slugifyName normalizes diacritics, punctuation and non-Latin names cleanly", () => {
  assert.equal(slugifyName("Minoo Bassari"), "minoo-bassari");
  assert.equal(slugifyName("José García-López"), "jose-garcia-lopez");
  assert.equal(slugifyName("Minoo_Bassari.hs38.cram"), "minoo-bassari-hs38-cram");
  assert.equal(slugifyName("Мария"), "");
  assert.equal(slugifyName("   "), "");
  assert.ok(slugifyName("a".repeat(80)).length <= 40);
});

test("#2190: personSlug and fileSlug respect useNames and omit names when privacy mode is off", () => {
  const id = "0652636882e74a1b9c5c2e2037aabb07";
  const suffix = idSuffix(id);
  assert.equal(personSlug({ id, name: "Minoo Bassari" }, true), `minoo-bassari-${suffix}`);
  assert.equal(personSlug({ id, name: "Minoo Bassari" }, false), suffix);
  assert.equal(personSlug({ id, name: "Мария" }, true), suffix);

  const fileId = "9c5c2e2037aabb070652636882e74a1b9c5c2e2037aabb070652636882e74a1b";
  const fileSuf = idSuffix(fileId);
  assert.equal(fileSlug({ id: fileId, name: "Minoo_30x.cram" }, true), `minoo-30x-cram-${fileSuf}`);
  assert.equal(fileSlug({ id: fileId, name: "Minoo_30x.cram" }, false), fileSuf);
  assert.equal(fileSlug({ id: fileId, name: "Minoo_30x.cram" }, true).includes("."), false);
});

test("#2190: findBySlug resolves by suffix across renames, privacy links and exact IDs", () => {
  const minoo = { id: "0652636882e74a1b9c5c2e2037aabb07", name: "Minoo K. Bassari" };
  const helen = { id: "9c5c2e2037aabb070652636882e74a1b", name: "Helen McDonald" };
  const oldSlug = personSlug({ id: minoo.id, name: "Minoo Bassari" }, true);
  const newSlug = personSlug(minoo, true);
  const opaqueSlug = personSlug(minoo, false);

  assert.notEqual(oldSlug, newSlug);
  assert.equal(extractSuffix(oldSlug), extractSuffix(newSlug));
  assert.equal(findBySlug([minoo, helen], oldSlug), minoo);
  assert.equal(findBySlug([minoo, helen], newSlug), minoo);
  assert.equal(findBySlug([minoo, helen], opaqueSlug), minoo);
  assert.equal(findBySlug([minoo, helen], minoo.id), minoo);
  assert.equal(findBySlug([minoo, helen], "not-in-library"), undefined);
  assert.equal(entitySlug(minoo.id, undefined, true), idSuffix(minoo.id));
});

test("#2190: shortJobId shortens UUIDs and long hex hashes and resolves back from jobs", () => {
  const uuid = "550e8400-e29b-41d4-a716-446655440000";
  const short = shortJobId(uuid);
  assert.equal(short, "550e8400");
  assert.equal(isShortJobSlug(short), true);
  assert.equal(shortJobId("20260105-100425-986af7"), "20260105-100425-986af7");
  assert.equal(shortJobId("saved-qc"), "saved-qc");
  assert.equal(isShortJobSlug("saved-qc"), false);

  assert.equal(resolveJobId("550e8400", [{ id: uuid }]), uuid);
  assert.equal(resolveJobId("550e8400", []), undefined);
  assert.equal(resolveJobId("saved-qc", []), "saved-qc");
  assert.equal(resolveJobId(uuid, []), uuid);
});

test("#2190: routeHref, routeFromLocation and parseRoute handle all /next paths and query params", () => {
  assert.equal(routeHref(""), "/next/");
  assert.equal(routeHref("library"), "/next/");
  assert.equal(routeHref("/next/"), "/next/");
  assert.equal(routeHref("people/minoo-bassari-8dsaf2"), "/next/people/minoo-bassari-8dsaf2");
  assert.equal(
    routeHref("tools/sort-index/minoo-bassari-8dsaf2", new URLSearchParams({ op: "bam/index" })),
    "/next/tools/sort-index/minoo-bassari-8dsaf2?op=bam%2Findex"
  );

  assert.equal(routeFromLocation("/next"), "library");
  assert.equal(routeFromLocation("/next/"), "library");
  assert.equal(routeFromLocation("/next/library"), "library");
  assert.equal(routeFromLocation("/next/people/minoo-8dsaf2"), "people/minoo-8dsaf2");
  assert.equal(routeFromLocation("/next/tools/call-variants", "?op=vcf%2Fcall"), "tools/call-variants?op=vcf%2Fcall");

  assert.equal(parseRoute("library").isLibrary, true);
  assert.equal(parseRoute("people/minoo-8dsaf2").personSlug, "minoo-8dsaf2");
  assert.deepEqual(parseRoute("ancestry/minoo-8dsaf2/sample-4k9p2a").ancestry, {
    personSlug: "minoo-8dsaf2",
    fileSlug: "sample-4k9p2a",
  });
  assert.deepEqual(parseRoute("convert/minoo-8dsaf2").convert, {
    personSlug: "minoo-8dsaf2",
    fileSlug: undefined,
  });
  assert.deepEqual(parseRoute("dna-test/minoo-8dsaf2").dnaTest, { personSlug: "minoo-8dsaf2" });
  assert.equal(parseRoute("add/minoo-8dsaf2").addPersonSlug, "minoo-8dsaf2");
  assert.equal(parseRoute("add/file/reads-4k9p2a").assignFileSlug, "reads-4k9p2a");
  assert.equal(parseRoute("jobs/550e8400").jobSlug, "550e8400");
  assert.equal(parseRoute("jobs/550e8400").jobsRoute, true);
  assert.equal(parseRoute("states").statesRoute, true);
  assert.equal(parseRoute("settings/network").settings, true);
  assert.equal(parseRoute("tools/programs").tools, false);

  const tool = parseRoute("tools/call-variants/minoo-8dsaf2/cram-4k9p2a?op=vcf%2Fcall");
  assert.equal(tool.tools, true);
  assert.equal(tool.toolSlug, "call-variants");
  assert.equal(tool.toolPersonSlug, "minoo-8dsaf2");
  assert.equal(tool.toolFileSlug, "cram-4k9p2a");
  assert.equal(tool.query.get("op"), "vcf/call");

  assert.equal(isInternalNextHref("/next/jobs"), true);
  assert.equal(isInternalNextHref("/next/assets/index.js"), false);
  assert.equal(isInternalNextHref("/classic/"), false);
});

test("#2190: syncRouteEntities and setUseNamesInLinks control personLinkSlug and fileLinkSlug", (t) => {
  t.after(() => {
    setUseNamesInLinks(true);
    syncRouteEntities([], []);
  });
  const person = {
    id: "0652636882e74a1b9c5c2e2037aabb07",
    name: "Minoo Bassari",
    files: [{ id: "f1", name: "minoo.cram" }],
  };
  syncRouteEntities([person], []);
  setUseNamesInLinks(true);
  assert.equal(useNamesInLinks(), true);
  assert.equal(personLinkSlug(person.id), `minoo-bassari-${idSuffix(person.id)}`);
  assert.equal(fileLinkSlug("f1"), `minoo-cram-${idSuffix("f1")}`);

  setUseNamesInLinks(false);
  assert.equal(useNamesInLinks(), false);
  assert.equal(personLinkSlug(person), idSuffix(person.id));
  assert.equal(fileLinkSlug("f1"), idSuffix("f1"));
});
