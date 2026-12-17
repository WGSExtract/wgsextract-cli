import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";
import { resolveAppRoute } from "../src/app-routing.ts";
import { fileHref } from "../src/routes/library/model.ts";
import { toolTaskHref } from "../src/tasks/routes.ts";
import { dependencyTarget } from "../src/settings/dependency-route.ts";
import { sha256Hex } from "../src/sha256.ts";
import {
  buildKeyMap,
  buildSuffixMap,
  clearJobIdCache,
  entitySlug,
  extractSuffix,
  fileSlug,
  findBySlug,
  formatEntitySlug,
  idKey,
  idSuffix,
  isShortJobSlug,
  personSlug,
  rememberShortJobId,
  resolveBySlug,
  resolveJob,
  resolveJobId,
  resolveJobRoute,
  resolveManyBySlug,
  shortJobId,
  slugifyName,
} from "../src/slugs.ts";
import {
  canonicalizeRoute,
  fileLinkSlug,
  isInternalNextHref,
  jobLinkSlug,
  parseRoute,
  personLinkSlug,
  routeFileKeys,
  routeFromLocation,
  routeHref,
  setUseNamesInLinks,
  syncRouteEntities,
  syncRouteJobs,
  useNamesInLinks,
} from "../src/router.ts";

test("#2190: sha256Hex matches Node crypto SHA-256", () => {
  for (const input of [
    "",
    "reginald",
    "0652636882e74a1b9c5c2e2037aabb07",
    "550e8400-e29b-41d4-a716-446655440000",
    "9c5c2e2037aabb070652636882e74a1b9c5c2e2037aabb070652636882e74a1b",
  ]) {
    assert.equal(sha256Hex(input), createHash("sha256").update(input).digest("hex"));
  }
});

test("#2190: idSuffix derives stable 6-char full-ID base36 suffixes for hex hashes, UUIDs and short IDs", () => {
  const hash = "0652636882e74a1b9c5c2e2037aabb070652636882e74a1b9c5c2e2037aabb07";
  const uuid = "06526368-82e7-4a1b-9c5c-2e2037aabb07";
  const suffix = idSuffix(hash);
  assert.match(suffix, /^[0-9a-z]{6}$/);
  assert.match(idSuffix(uuid), /^[0-9a-z]{6}$/);
  assert.equal(idSuffix(hash), suffix);
  assert.notEqual(idSuffix(uuid), suffix);
  assert.match(idSuffix("reginald"), /^[0-9a-z]{6}$/);
  assert.notEqual(idSuffix("reginald"), idSuffix("helen"));
  assert.equal(idSuffix("reginald").includes("reginald"), false);
});

test("#2190: formerly colliding IDs 06526368... and 06526369... get distinct suffixes across opaque links and renames", () => {
  const first = { id: "0652636882e74a1b9c5c2e2037aabb07", name: "Minoo Bassari" };
  const second = { id: "0652636982e74a1b9c5c2e2037aabb07", name: "Helen McDonald" };
  const known = [first.id, second.id];

  const firstOpaque = personSlug(first, false, known);
  const secondOpaque = personSlug(second, false, known);
  assert.notEqual(firstOpaque, secondOpaque);
  assert.equal(findBySlug([first, second], firstOpaque), first);
  assert.equal(findBySlug([first, second], secondOpaque), second);

  // Renamed bookmarks still resolve to the exact intended person.
  const secondOldNamed = personSlug({ id: second.id, name: "Helen Old" }, true, known);
  const firstRenamed = { ...first, name: "Minoo K. Bassari" };
  const secondRenamed = { ...second, name: "Helen New" };
  assert.equal(findBySlug([firstRenamed, secondRenamed], secondOldNamed), secondRenamed);
  assert.equal(findBySlug([firstRenamed, secondRenamed], secondOpaque), secondRenamed);
});

test("#2190: colliding 6-char suffixes extend until unique and reject ambiguous lookups instead of returning matches[0]", (t) => {
  t.after(() => {
    setUseNamesInLinks(true);
    syncRouteEntities([], []);
  });
  // Real SHA-256 base36 6-char prefix collision: both start with "5qwz0y".
  const first = { id: "sample-4437", name: "Alice One", files: [{ id: "sample-4437", name: "one.cram" }] };
  const second = { id: "sample-7446", name: "Bob Two", files: [{ id: "sample-7446", name: "two.cram" }] };
  assert.equal(idSuffix(first.id), "5qwz0y");
  assert.equal(idSuffix(second.id), "5qwz0y");

  const extended1 = idSuffix(first.id, [first.id, second.id]);
  const extended2 = idSuffix(second.id, [first.id, second.id]);
  assert.equal(extended1, "5qwz0yp");
  assert.equal(extended2, "5qwz0y3");

  syncRouteEntities([first, second], []);
  setUseNamesInLinks(false);
  assert.equal(personLinkSlug(first), "5qwz0yp");
  assert.equal(personLinkSlug(second), "5qwz0y3");
  const firstFile = first.files[0];
  const secondFile = second.files[0];
  assert.ok(firstFile && secondFile);
  assert.equal(fileLinkSlug(firstFile), "5qwz0yp");
  assert.equal(fileLinkSlug(secondFile), "5qwz0y3");

  // Ambiguous 6-char suffix (opaque or named) MUST be rejected, never falling back to matches[0].
  assert.deepEqual(resolveBySlug([first, second], "5qwz0y"), { status: "ambiguous" });
  assert.deepEqual(resolveBySlug([first, second], "alice-one-5qwz0y"), { status: "ambiguous" });
  assert.equal(findBySlug([first, second], "5qwz0y"), undefined);
  assert.equal(findBySlug([first, second], "alice-one-5qwz0y"), undefined);

  // Extended unique suffixes and full base36 keys always resolve uniquely; raw IDs do not match.
  assert.deepEqual(resolveBySlug([first, second], "5qwz0yp"), { status: "matched", item: first });
  assert.deepEqual(resolveBySlug([first, second], "5qwz0y3"), { status: "matched", item: second });
  assert.deepEqual(resolveBySlug([first, second], "renamed-person-5qwz0y3"), { status: "matched", item: second });
  assert.deepEqual(resolveBySlug([first, second], idKey(first.id)), { status: "matched", item: first });
  assert.deepEqual(resolveBySlug([first, second], idKey(second.id)), { status: "matched", item: second });
  assert.deepEqual(resolveBySlug([first, second], first.id), { status: "not_found" });
  assert.deepEqual(resolveBySlug([first, second], second.id), { status: "not_found" });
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

test("#2190: findBySlug resolves by suffix across renames and privacy links, rejecting raw IDs", () => {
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
  assert.equal(findBySlug([minoo, helen], idKey(minoo.id)), minoo);
  assert.equal(findBySlug([minoo, helen], minoo.id), undefined);
  assert.equal(findBySlug([minoo, helen], "not-in-library"), undefined);
  assert.equal(entitySlug(minoo.id, undefined, true), idSuffix(minoo.id));
});

test("#2190: shortJobId extends colliding UUIDs and resolveJob rejects ambiguous prefixes", (t) => {
  t.after(() => {
    clearJobIdCache();
    syncRouteJobs([]);
  });
  clearJobIdCache();
  const uuid1 = "550e8400-e29b-41d4-a716-446655440000";
  const uuid2 = "550e8400-e29b-41d4-a716-446655440001";
  const uuid3 = "550e8400-aaaa-41d4-a716-446655440000";

  assert.equal(shortJobId(uuid1), "550e8400");
  assert.equal(isShortJobSlug("550e8400"), true);
  assert.equal(shortJobId("20260105-100425-986af7"), "20260105-100425-986af7");
  assert.equal(shortJobId("saved-qc"), "saved-qc");
  assert.equal(isShortJobSlug("saved-qc"), false);

  // Single job resolves by 8-char prefix.
  assert.deepEqual(resolveJob("550e8400", [{ id: uuid1 }]), { status: "matched", id: uuid1 });
  assert.equal(resolveJobId("550e8400", []), undefined);
  assert.equal(resolveJobId("saved-qc", []), "saved-qc");
  assert.equal(resolveJobId(uuid1, []), uuid1);

  // Colliding UUIDs differing only at the last nibble extend to full UUIDs.
  syncRouteJobs([{ id: uuid1 }, { id: uuid2 }]);
  assert.equal(jobLinkSlug(uuid1), uuid1);
  assert.equal(jobLinkSlug(uuid2), uuid2);
  assert.equal(shortJobId(uuid1, [uuid1, uuid2]), uuid1);
  assert.equal(shortJobId(uuid2, [uuid1, uuid2]), uuid2);

  // Ambiguous 8-char prefix MUST be rejected even when cached.
  rememberShortJobId(uuid1);
  rememberShortJobId(uuid2);
  assert.deepEqual(resolveJob("550e8400", [{ id: uuid1 }, { id: uuid2 }]), { status: "ambiguous" });
  assert.equal(resolveJobId("550e8400", [{ id: uuid1 }, { id: uuid2 }]), undefined);
  assert.deepEqual(resolveJob("550e8400", []), { status: "ambiguous" });

  // Full UUID always resolves uniquely even when colliding peers exist.
  assert.deepEqual(resolveJob(uuid1, [{ id: uuid1 }, { id: uuid2 }]), { status: "matched", id: uuid1 });
  assert.deepEqual(resolveJob(uuid2, [{ id: uuid1 }, { id: uuid2 }]), { status: "matched", id: uuid2 });

  // UUIDs diverging at char 9 extend to 9-char unique hex prefixes; while uuid2 stays cached, "550e8400e" is still ambiguous.
  assert.equal(shortJobId(uuid1, [uuid1, uuid3]), "550e8400e");
  assert.equal(shortJobId(uuid3, [uuid1, uuid3]), "550e8400a");
  assert.equal(isShortJobSlug("550e8400e"), true);
  assert.deepEqual(resolveJob("550e8400e", [{ id: uuid1 }, { id: uuid3 }]), { status: "ambiguous" });
  assert.deepEqual(resolveJob("550e8400a", [{ id: uuid1 }, { id: uuid3 }]), { status: "matched", id: uuid3 });
  clearJobIdCache();
  assert.deepEqual(resolveJob("550e8400e", [{ id: uuid1 }, { id: uuid3 }]), { status: "matched", id: uuid1 });
  assert.deepEqual(resolveJob("550e8400a", [{ id: uuid1 }, { id: uuid3 }]), { status: "matched", id: uuid3 });
});

test("#2279: resolveJob checks the union of listed and cached job IDs", (t) => {
  t.after(() => {
    clearJobIdCache();
    syncRouteJobs([]);
  });
  clearJobIdCache();
  const cachedId = "12345678-abcd-41d4-a716-446655440000";
  const listedId = "12345678-dead-41d4-a716-446655440000";
  const otherId = "99999999-aaaa-41d4-a716-446655440000";
  const fullHexId = "12345678abcd41d4a716446655440001";

  // 1. Unique match from listed snapshot alone.
  assert.deepEqual(resolveJob("12345678", [{ id: listedId }]), { status: "matched", id: listedId });

  // 2. Cached-only match (snapshot is empty or only contains unrelated jobs).
  rememberShortJobId(cachedId);
  assert.deepEqual(resolveJob("12345678", []), { status: "matched", id: cachedId });
  assert.deepEqual(resolveJob("12345678", [{ id: otherId }]), { status: "matched", id: cachedId });
  assert.equal(resolveJobId("12345678", [{ id: otherId }]), cachedId);

  // Same full ID in both listed and cache is deduplicated and still a unique match.
  assert.deepEqual(resolveJob("12345678", [{ id: cachedId }]), { status: "matched", id: cachedId });

  // 3. Listed-vs-cached collision MUST fail as ambiguous instead of opening the listed job.
  assert.deepEqual(resolveJob("12345678", [{ id: listedId }]), { status: "ambiguous" });
  assert.equal(resolveJobId("12345678", [{ id: listedId }]), undefined);
  assert.deepEqual(resolveJobRoute("12345678", [{ id: listedId }], true), { status: "ambiguous" });

  // Extended prefix disambiguates across the listed-vs-cached union.
  assert.deepEqual(resolveJob("12345678a", [{ id: listedId }]), { status: "matched", id: cachedId });
  assert.deepEqual(resolveJob("12345678d", [{ id: listedId }]), { status: "matched", id: listedId });

  // 4. Full IDs (UUID or 32-char hex) still resolve uniquely even alongside colliding peers.
  assert.deepEqual(resolveJob(cachedId, [{ id: listedId }]), { status: "matched", id: cachedId });
  assert.deepEqual(resolveJob(listedId, [{ id: listedId }]), { status: "matched", id: listedId });
  assert.deepEqual(resolveJob(fullHexId, [{ id: listedId }, { id: fullHexId }]), {
    status: "matched",
    id: fullHexId,
  });
  assert.deepEqual(resolveJobRoute(cachedId, [{ id: listedId }], false), { status: "matched", id: cachedId });

  // Before the initial Jobs snapshot arrives, a short prefix waits instead of prematurely opening a cached ID.
  assert.deepEqual(resolveJobRoute("12345678", [], false), { status: "resolving" });
  const pendingAppRoute = resolveAppRoute({
    route: "jobs/12345678",
    parsed: parseRoute("jobs/12345678"),
    people: [],
    unassigned: [],
    jobs: [],
    jobsUpdated: undefined,
    adding: false,
    toolSettings: false,
  });
  assert.equal(pendingAppRoute.jobResolving, true);
  assert.equal(pendingAppRoute.jobId, undefined);
  assert.equal(pendingAppRoute.jobAmbiguous, false);

  // Once the snapshot arrives with a colliding listed ID, Jobs route fails as ambiguous.
  const collidingAppRoute = resolveAppRoute({
    route: "jobs/12345678",
    parsed: parseRoute("jobs/12345678"),
    people: [],
    unassigned: [],
    jobs: [{ id: listedId } as never],
    jobsUpdated: 1,
    adding: false,
    toolSettings: false,
  });
  assert.equal(collidingAppRoute.jobAmbiguous, true);
  assert.equal(collidingAppRoute.jobId, undefined);
  assert.equal(collidingAppRoute.jobResolving, false);

  // Once the snapshot arrives without a colliding listed ID, cached-only short ID resolves cleanly.
  const cachedOnlyAppRoute = resolveAppRoute({
    route: "jobs/12345678",
    parsed: parseRoute("jobs/12345678"),
    people: [],
    unassigned: [],
    jobs: [{ id: otherId } as never],
    jobsUpdated: 1,
    adding: false,
    toolSettings: false,
  });
  assert.equal(cachedOnlyAppRoute.jobAmbiguous, false);
  assert.equal(cachedOnlyAppRoute.jobResolving, false);
  assert.equal(cachedOnlyAppRoute.jobId, cachedId);
});

test("#2190: privacy-off canonicalization strips names from tasks, add-person, file assignment, ?source= and ?from=", (t) => {
  t.after(() => {
    setUseNamesInLinks(true);
    syncRouteEntities([], []);
  });
  const person = {
    id: "0652636882e74a1b9c5c2e2037aabb07",
    name: "Minoo Bassari",
    files: [
      {
        id: "9c5c2e2037aabb070652636882e74a1b9c5c2e2037aabb070652636882e74a1b",
        name: "Minoo_30x.cram",
        tag: "CRAM",
      },
    ],
  };
  const unassignedFile = {
    id: "aaaa1111222233334444555566667777",
    name: "Unassigned_Reads.bam",
    tag: "BAM",
  };
  syncRouteEntities([person], [unassignedFile]);
  setUseNamesInLinks(true);

  const personFile = person.files[0];
  assert.ok(personFile);
  const namedPerson = personLinkSlug(person);
  const namedFile = fileLinkSlug(personFile);
  const namedUnassigned = fileLinkSlug(unassignedFile);
  assert.ok(namedPerson.includes("minoo"));
  assert.ok(namedFile.includes("minoo"));
  assert.ok(namedUnassigned.includes("unassigned-reads"));

  setUseNamesInLinks(false);
  const opaquePerson = personLinkSlug(person);
  const opaqueFile = fileLinkSlug(personFile);
  const opaqueUnassigned = fileLinkSlug(unassignedFile);
  assert.equal(opaquePerson.includes("minoo"), false);
  assert.equal(opaqueFile.includes("minoo"), false);

  const entities = { people: [person], unassigned: [unassignedFile] };

  // Task route with person, file, ?op= and ?source=
  const namedTool = `task/variants/${namedPerson}/${namedFile}?op=call%2Fall&source=${namedFile}&source=${namedUnassigned}`;
  const canonicalTool = canonicalizeRoute(namedTool, entities);
  assert.equal(
    canonicalTool,
    `task/variants/${opaquePerson}/${opaqueFile}?op=call%2Fall&source=${opaqueFile}&source=${opaqueUnassigned}`
  );
  assert.equal(canonicalTool?.toLowerCase().includes("minoo"), false);
  assert.equal(canonicalTool?.toLowerCase().includes("unassigned-reads"), false);

  // Unassigned task route
  assert.equal(
    canonicalizeRoute(`task/check/unassigned/${namedUnassigned}`, entities),
    `task/check/unassigned/${opaqueUnassigned}`
  );

  // Add-person and file-assignment routes
  assert.equal(canonicalizeRoute(`add/${namedPerson}`, entities), `add/${opaquePerson}`);
  assert.equal(canonicalizeRoute(`add/file/${namedUnassigned}`, entities), `add/file/${opaqueUnassigned}`);

  // Dependency route ?from= canonicalization (and dependencyTarget)
  assert.ok(canonicalTool);
  const namedDependency = `programs?tool=freebayes&from=${encodeURIComponent(namedTool)}`;
  const canonicalDependency = canonicalizeRoute(namedDependency, entities);
  assert.equal(canonicalDependency, `programs?tool=freebayes&from=${encodeURIComponent(canonicalTool)}`);
  assert.equal(canonicalDependency?.toLowerCase().includes("minoo"), false);

  const target = dependencyTarget(
    { code: "tool_missing", severity: "error", tool: "freebayes", message: "missing" },
    namedTool
  );
  assert.equal(target?.href, `/next/programs?tool=freebayes&from=${encodeURIComponent(canonicalTool)}`);

  // resolveAppRoute returns canonicalHref and canonicalDependencyFrom for dependency routes
  const resolved = resolveAppRoute({
    route: namedTool,
    liveRoute: namedDependency,
    parsed: parseRoute(namedTool),
    people: [person as never],
    unassigned: [unassignedFile as never],
    jobs: [],
    jobsUpdated: 1,
    adding: false,
    toolSettings: true,
    dependencyFrom: namedTool,
  });
  assert.equal(resolved.canonicalHref, `/next/${canonicalDependency}`);
  assert.equal(resolved.canonicalDependencyFrom, canonicalTool);
});

test("#2190: privacy-off canonicalization rewrites unresolved person/file segments to their suffix", (t) => {
  t.after(() => {
    setUseNamesInLinks(true);
    syncRouteEntities([], []);
  });
  const person = {
    id: "0652636882e74a1b9c5c2e2037aabb07",
    name: "Minoo Bassari",
    files: [{ id: "file-present", name: "present.cram" }],
  };
  const entities = { people: [person], unassigned: [] };
  syncRouteEntities([person], []);
  const minooSuf = idSuffix(person.id);

  // With names on, unresolved segments are left untouched.
  setUseNamesInLinks(true);
  assert.equal(canonicalizeRoute("people/deleted-person-abc123", entities), undefined);
  assert.equal(canonicalizeRoute("task/haplogroups/deleted-person-abc123/deleted-file-def456", entities), undefined);
  assert.equal(canonicalizeRoute("task/variants/deleted-person-abc123/deleted-file-def456", entities), undefined);

  // With names off, unresolved named segments are stripped to their suffix.
  setUseNamesInLinks(false);
  assert.equal(canonicalizeRoute("people/deleted-person-abc123", entities), "people/abc123");
  assert.equal(canonicalizeRoute("people/abc123", entities), undefined);
  assert.equal(
    canonicalizeRoute("task/haplogroups/deleted-person-abc123/deleted-file-def456", entities),
    "task/haplogroups/abc123/def456"
  );
  assert.equal(
    canonicalizeRoute(`task/convert/minoo-bassari-${minooSuf}/deleted-file-def456`, entities),
    `task/convert/${minooSuf}/def456`
  );
  assert.equal(canonicalizeRoute("task/microarray/deleted-person-abc123", entities), "task/microarray/abc123");
  assert.equal(canonicalizeRoute("tasks/deleted-person-abc123", entities), "tasks/abc123");
  assert.equal(canonicalizeRoute("gene/deleted-person-abc123/deleted-file-def456", entities), "gene/abc123/def456");
  assert.equal(canonicalizeRoute("add/deleted-person-abc123", entities), "add/abc123");
  assert.equal(canonicalizeRoute("add/file/deleted-file-def456", entities), "add/file/def456");
  assert.equal(
    canonicalizeRoute("task/check/unassigned/deleted-file-def456", entities),
    "task/check/unassigned/def456"
  );
  assert.equal(
    canonicalizeRoute(
      "task/variants/deleted-person-abc123/deleted-file-def456?op=call%2Fall&source=deleted-src-ghi789",
      entities
    ),
    "task/variants/abc123/def456?op=call%2Fall&source=ghi789"
  );
});

test("#2190: person document title hides person name when useNamesInLinks is false", (t) => {
  t.after(() => {
    setUseNamesInLinks(true);
    syncRouteEntities([], []);
  });
  const person = {
    id: "0652636882e74a1b9c5c2e2037aabb07",
    name: "Minoo Bassari",
    files: [],
  };
  const route = `people/${personSlug(person, false)}`;
  setUseNamesInLinks(true);
  const named = resolveAppRoute({
    route,
    parsed: parseRoute(route),
    people: [person],
    unassigned: [],
    jobs: [],
    jobsUpdated: 1,
    adding: false,
    toolSettings: false,
  });
  assert.equal(named.title, "Minoo Bassari · WGS Extract");

  setUseNamesInLinks(false);
  const hidden = resolveAppRoute({
    route,
    parsed: parseRoute(route),
    people: [person],
    unassigned: [],
    jobs: [],
    jobsUpdated: 1,
    adding: false,
    toolSettings: false,
  });
  assert.equal(hidden.title, "Person · WGS Extract");
  assert.equal(hidden.title.includes("Minoo"), false);
});

test("#2190: unknown top-level path /next/foo falls back safely to Library", () => {
  assert.equal(routeFromLocation("/next/foo"), "foo");
  const parsed = parseRoute("foo");
  assert.equal(parsed.isLibrary, false);
  assert.equal(parsed.personSlug, undefined);
  assert.equal(parsed.jobsRoute, false);
  assert.equal(parsed.task, undefined);
  assert.equal(parsed.tasks, undefined);
  assert.equal(parsed.settings, false);
  assert.equal(parsed.access, null);
  const resolved = resolveAppRoute({
    route: "foo",
    parsed,
    people: [],
    unassigned: [],
    jobs: [],
    jobsUpdated: 1,
    adding: false,
    toolSettings: false,
  });
  assert.equal(resolved.title, "Library · WGS Extract");
  assert.equal(resolved.canonicalHref, undefined);
});

test("#2301: toolTaskHref preserves unresolved path segments verbatim without double-hashing", () => {
  assert.equal(
    toolTaskHref("deepvariant", {
      personSegment: "minoo-bassari-abc123",
      fileSegment: "minoo-30x-cram-def456",
      op: "call/small",
    }),
    "/next/task/variants/minoo-bassari-abc123/minoo-30x-cram-def456?tool=deepvariant&op=call%2Fsmall"
  );
  assert.equal(
    toolTaskHref("file-info", { fileSegment: "reads-def456" }),
    "/next/task/check/unassigned/reads-def456?tool=file-info"
  );
});

test("#2190: routeHref, routeFromLocation and parseRoute handle all /next paths and query params", () => {
  assert.equal(routeHref(""), "/next/");
  assert.equal(routeHref("/next/"), "/next/");
  assert.equal(routeHref("library"), "/next/library");
  assert.equal(routeHref("people/minoo-bassari-8dsaf2"), "/next/people/minoo-bassari-8dsaf2");
  assert.equal(
    routeHref("task/check/minoo-bassari-8dsaf2", new URLSearchParams({ op: "reads/index" })),
    "/next/task/check/minoo-bassari-8dsaf2?op=reads%2Findex"
  );

  assert.equal(routeFromLocation("/next"), "");
  assert.equal(routeFromLocation("/next/"), "");
  assert.equal(routeFromLocation("/next/library"), "library");
  assert.equal(routeFromLocation("/next/people/minoo-8dsaf2"), "people/minoo-8dsaf2");
  assert.equal(routeFromLocation("/next/task/variants", "?op=call%2Fall"), "task/variants?op=call%2Fall");

  assert.equal(parseRoute("").isLibrary, true);
  assert.equal(parseRoute("library").isLibrary, false);
  assert.equal(parseRoute("people/minoo-8dsaf2").personSlug, "minoo-8dsaf2");
  assert.deepEqual(parseRoute("tasks").tasks, { personSlug: undefined });
  assert.deepEqual(parseRoute("tasks/minoo-8dsaf2").tasks, { personSlug: "minoo-8dsaf2" });
  assert.deepEqual(parseRoute("task/haplogroups/minoo-8dsaf2/sample-4k9p2a").task, {
    id: "haplogroups",
    personSlug: "minoo-8dsaf2",
    fileSlug: "sample-4k9p2a",
  });
  assert.deepEqual(parseRoute("task/convert/minoo-8dsaf2").task, {
    id: "convert",
    personSlug: "minoo-8dsaf2",
    fileSlug: undefined,
  });
  assert.equal(parseRoute("task").task, undefined);
  assert.deepEqual(parseRoute("gene/minoo-8dsaf2").gene, { personSlug: "minoo-8dsaf2", fileSlug: undefined });
  assert.equal(parseRoute("add/minoo-8dsaf2").addPersonSlug, "minoo-8dsaf2");
  assert.equal(parseRoute("add/file/reads-4k9p2a").assignFileSlug, "reads-4k9p2a");
  assert.equal(parseRoute("jobs/550e8400").jobSlug, "550e8400");
  assert.equal(parseRoute("jobs/550e8400").jobsRoute, true);
  assert.equal(parseRoute("states").statesRoute, true);
  assert.equal(parseRoute("settings/network").settings, true);
  assert.equal(parseRoute("report-issue").reportIssue, true);
  assert.equal(parseRoute("report-issue").settings, false);
  assert.equal(routeHref("report-issue"), "/next/report-issue");
  assert.equal(routeFromLocation("/next/report-issue"), "report-issue");
  assert.equal(canonicalizeRoute("report-issue"), undefined);
  assert.equal(parseRoute("viewer").access, "viewer");
  assert.equal(parseRoute("phone").access, null);
  assert.equal(routeHref("/next/settings#report-issue"), "/next/settings#report-issue");
  assert.equal(parseRoute("programs").task, undefined);

  const task = parseRoute("task/variants/minoo-8dsaf2/cram-4k9p2a?tool=deepvariant&op=call%2Fsmall");
  assert.deepEqual(task.task, { id: "variants", personSlug: "minoo-8dsaf2", fileSlug: "cram-4k9p2a" });
  assert.equal(task.query.get("tool"), "deepvariant");
  assert.equal(task.query.get("op"), "call/small");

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

test("#2190: syncRouteEntities precomputes unique suffixes beyond the 2048 fallback cache without thrashing", (t) => {
  t.after(() => {
    setUseNamesInLinks(true);
    syncRouteEntities([], []);
  });
  const people = Array.from({ length: 2200 }, (_, i) => ({
    id: `person-${i}`,
    name: `Person ${i}`,
    files: [{ id: `file-${i}`, name: `sample-${i}.cram` }],
  }));
  syncRouteEntities(people, []);
  setUseNamesInLinks(false);
  const seen = new Set<string>();
  for (const person of people) seen.add(personLinkSlug(person));
  assert.equal(seen.size, people.length);
  const firstPersonFile = people[0]?.files[0];
  const lastPersonFile = people[2199]?.files[0];
  assert.ok(firstPersonFile && lastPersonFile);
  assert.equal(fileLinkSlug(firstPersonFile), idSuffix(firstPersonFile.id));
  assert.equal(fileLinkSlug(lastPersonFile), idSuffix(lastPersonFile.id));
});

test("#2279: multi-source lookups reuse one precomputed file-key map instead of rehashing per source", (t) => {
  t.after(() => {
    setUseNamesInLinks(true);
    syncRouteEntities([], []);
  });
  // Exceed the 2,048-entry fallback keyCache so per-source scanning would thrash without a shared map.
  const files = Array.from({ length: 2200 }, (_, i) => ({
    id: `tool-source-file-${i}`,
    name: `sample-${i}.vcf.gz`,
  }));
  const expectedKeys = buildKeyMap(files.map((entry) => entry.id));
  const expectedSuffixes = buildSuffixMap(expectedKeys);
  const targets = [files[0], files[733], files[1500], files[2199]].filter(
    (entry): entry is (typeof files)[number] => entry !== undefined
  );
  assert.equal(targets.length, 4);
  const sourceSlugs = targets.map((entry) => formatEntitySlug(expectedSuffixes.get(entry.id) ?? "", entry.name, true));

  let hashCalls = 0;
  const countingHash = (value: string) => {
    hashCalls += 1;
    return sha256Hex(value);
  };

  // Without a prior routing map, resolving N=4 sources hashes each file once, not N times.
  const coldResults = resolveManyBySlug(files, sourceSlugs, undefined, countingHash);
  assert.equal(hashCalls, files.length);
  assert.deepEqual(
    coldResults.map(({ lookup }) => (lookup.status === "matched" ? lookup.item.id : undefined)),
    targets.map((entry) => entry.id)
  );

  // With the shared routing map synced, multi-source resolution performs zero extra hashes.
  syncRouteEntities([{ id: "large-owner", name: "Large Owner", files }], []);
  hashCalls = 0;
  const syncedResults = resolveManyBySlug(files, sourceSlugs, routeFileKeys(), countingHash);
  assert.equal(hashCalls, 0);
  assert.deepEqual(
    syncedResults.map(({ lookup }) => (lookup.status === "matched" ? lookup.item.id : undefined)),
    targets.map((entry) => entry.id)
  );

  // Adding one unsynced file reuses the routing map for existing files and hashes only the new file.
  const added = { id: "tool-source-file-added", name: "added.vcf.gz" };
  const addedSlug = formatEntitySlug(
    buildSuffixMap(buildKeyMap([...files.map((entry) => entry.id), added.id], expectedKeys)).get(added.id) ?? "",
    added.name,
    true
  );
  hashCalls = 0;
  const partialResults = resolveManyBySlug(
    [...files, added],
    [...sourceSlugs, addedSlug],
    routeFileKeys(),
    countingHash
  );
  assert.equal(hashCalls, 1);
  assert.deepEqual(
    partialResults.map(({ lookup }) => (lookup.status === "matched" ? lookup.item.id : undefined)),
    [...targets.map((entry) => entry.id), added.id]
  );
});

test("#2751: file detail routes parse, canonicalize across privacy modes, hide titles, and fall back safely", (t) => {
  t.after(() => {
    setUseNamesInLinks(true);
    syncRouteEntities([], []);
  });
  const person = {
    id: "0652636882e74a1b9c5c2e2037aabb07",
    name: "Minoo Bassari",
    files: [
      {
        id: "9c5c2e2037aabb070652636882e74a1b9c5c2e2037aabb070652636882e74a1b",
        name: "Minoo_30x.cram",
        tag: "CRAM",
      },
    ],
  };
  const unassignedFile = {
    id: "aaaa1111222233334444555566667777",
    name: "Unassigned_Reads.fastq.gz",
    tag: "FASTQ",
  };
  const personFile = person.files[0];
  assert.ok(personFile);

  syncRouteEntities([person], [unassignedFile]);
  setUseNamesInLinks(true);

  const namedPerson = personLinkSlug(person);
  const namedFile = fileLinkSlug(personFile);
  const namedUnassigned = fileLinkSlug(unassignedFile);

  // parseRoute recognizes both assigned and unassigned file detail routes without disturbing /people/<slug>.
  assert.deepEqual(parseRoute(`people/${namedPerson}/files/${namedFile}`).fileRoute, {
    personSlug: namedPerson,
    fileSlug: namedFile,
  });
  assert.equal(parseRoute(`people/${namedPerson}/files/${namedFile}`).personSlug, undefined);
  assert.deepEqual(parseRoute(`files/${namedUnassigned}`).fileRoute, { fileSlug: namedUnassigned });
  assert.equal(parseRoute(`people/${namedPerson}`).fileRoute, undefined);
  assert.equal(parseRoute(`people/${namedPerson}`).personSlug, namedPerson);

  // fileHref builds canonical named URLs and switches to opaque suffixes when names are off.
  assert.equal(fileHref(person, personFile), `/next/people/${namedPerson}/files/${namedFile}`);
  assert.equal(fileHref(undefined, unassignedFile), `/next/files/${namedUnassigned}`);

  const entities = { people: [person], unassigned: [unassignedFile] };

  // resolveAppRoute resolves assigned & unassigned files with clean breadcrumbs and titles.
  const assignedResolved = resolveAppRoute({
    route: `people/${namedPerson}/files/${namedFile}`,
    parsed: parseRoute(`people/${namedPerson}/files/${namedFile}`),
    people: [person as never],
    unassigned: [unassignedFile as never],
    jobs: [],
    jobsUpdated: 1,
    adding: false,
    toolSettings: false,
  });
  assert.equal(assignedResolved.activeScreen, "file");
  assert.equal(assignedResolved.filePerson?.id, person.id);
  assert.equal(assignedResolved.file?.id, personFile.id);
  assert.deepEqual(assignedResolved.back, { label: "Minoo Bassari", href: `/next/people/${namedPerson}` });
  assert.equal(assignedResolved.title, "Minoo_30x.cram · WGS Extract");

  const unassignedResolved = resolveAppRoute({
    route: `files/${namedUnassigned}`,
    parsed: parseRoute(`files/${namedUnassigned}`),
    people: [person as never],
    unassigned: [unassignedFile as never],
    jobs: [],
    jobsUpdated: 1,
    adding: false,
    toolSettings: false,
  });
  assert.equal(unassignedResolved.activeScreen, "file");
  assert.equal(unassignedResolved.filePerson, undefined);
  assert.equal(unassignedResolved.file?.id, unassignedFile.id);
  assert.deepEqual(unassignedResolved.back, { label: "Library", href: "/next/" });
  assert.equal(unassignedResolved.title, "Unassigned_Reads.fastq.gz · WGS Extract");

  // Privacy-off mode strips both person and file names from URLs and hides them in document.title.
  setUseNamesInLinks(false);
  const opaquePerson = personLinkSlug(person);
  const opaqueFile = fileLinkSlug(personFile);
  const opaqueUnassigned = fileLinkSlug(unassignedFile);
  assert.equal(fileHref(person, personFile), `/next/people/${opaquePerson}/files/${opaqueFile}`);
  assert.equal(fileHref(undefined, unassignedFile), `/next/files/${opaqueUnassigned}`);
  assert.equal(
    canonicalizeRoute(`people/${namedPerson}/files/${namedFile}`, entities),
    `people/${opaquePerson}/files/${opaqueFile}`
  );
  assert.equal(canonicalizeRoute(`files/${namedUnassigned}`, entities), `files/${opaqueUnassigned}`);
  assert.equal(
    canonicalizeRoute("people/deleted-person-abc123/files/deleted-file-def456", entities),
    "people/abc123/files/def456"
  );
  assert.equal(canonicalizeRoute("files/deleted-file-def456", entities), "files/def456");

  const privacyOffResolved = resolveAppRoute({
    route: `people/${namedPerson}/files/${namedFile}`,
    parsed: parseRoute(`people/${namedPerson}/files/${namedFile}`),
    people: [person as never],
    unassigned: [unassignedFile as never],
    jobs: [],
    jobsUpdated: 1,
    adding: false,
    toolSettings: false,
  });
  assert.equal(privacyOffResolved.canonicalHref, `/next/people/${opaquePerson}/files/${opaqueFile}`);
  assert.equal(privacyOffResolved.title, "File · WGS Extract");
  assert.equal(privacyOffResolved.title.includes("Minoo"), false);

  // Missing file under a known person falls back cleanly with a back link to the person.
  const missingFileResolved = resolveAppRoute({
    route: `people/${opaquePerson}/files/missing-def456`,
    parsed: parseRoute(`people/${opaquePerson}/files/missing-def456`),
    people: [person as never],
    unassigned: [unassignedFile as never],
    jobs: [],
    jobsUpdated: 1,
    adding: false,
    toolSettings: false,
  });
  assert.equal(missingFileResolved.file, undefined);
  assert.equal(missingFileResolved.filePerson?.id, person.id);
  assert.equal(missingFileResolved.fileAmbiguous, false);
  assert.deepEqual(missingFileResolved.back, { label: "Minoo Bassari", href: `/next/people/${opaquePerson}` });
  assert.equal(missingFileResolved.title, "File · WGS Extract");
});
