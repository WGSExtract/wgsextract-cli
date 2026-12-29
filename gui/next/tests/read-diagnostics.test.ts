import assert from "node:assert/strict";
import test from "node:test";
import { readDiagnostics } from "../src/routes/library/read-diagnostics.ts";
import { languages, message, setLocale } from "../src/locale.ts";
import type { Person } from "../src/library.ts";

test("read diagnostics name the default, all alternatives and the existing control in every language", () => {
  const person: Person = {
    id: "sample",
    name: "Sample",
    files: [],
    read_diagnostics: {
      status: "complete_pair",
      selected: ["a_R1.fq", "a_R2.fq"],
      alternative_sets: 2,
      choice: "default",
      warnings: [],
    },
  };
  try {
    for (const locale of Object.keys(languages) as (keyof typeof languages)[]) {
      setLocale(locale);
      const notes = readDiagnostics(person);
      assert.equal(notes.length, 1);
      const [note] = notes;
      assert.ok(note);
      assert.ok(note.includes("a_R1.fq + a_R2.fq"));
      assert.ok(note.includes("2"));
      assert.ok(note.includes(message("next.libraryMeta.setPrimary")));
      assert.ok(!note.includes("next.reads."));
      assert.ok(!note.includes("%{"));
    }
  } finally {
    setLocale("en");
  }
});

test("single choices stay quiet and unresolved defaults stay entry-local", () => {
  const person: Person = {
    id: "sample",
    name: "Sample",
    files: [],
    read_diagnostics: {
      status: "single_end",
      selected: ["read.fq"],
      alternative_sets: 0,
      choice: "default",
      warnings: [],
    },
  };
  assert.deepEqual(readDiagnostics(person), []);
  assert.equal(readDiagnostics({ ...person, read_defaults_unresolved: true }).length, 1);
  assert.deepEqual(readDiagnostics({ id: "other", name: "Other", files: [] }), []);
});
