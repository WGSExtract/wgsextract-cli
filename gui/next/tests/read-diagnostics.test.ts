import assert from "node:assert/strict";
import test from "node:test";
import { readDiagnostics, readSelectionWarning } from "../src/routes/library/read-diagnostics.ts";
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

test("read-selection result warnings are localized and older warnings are preserved", () => {
  try {
    for (const locale of Object.keys(languages) as (keyof typeof languages)[]) {
      setLocale(locale);
      const warning = {
        code: "read_selection",
        message: "English fallback",
        details: {
          read_status: "complete_pair",
          read_choice: "saved",
          read_r1: "R1.fq",
          read_r2: "R2.fq",
          alternative_sets: 1,
        },
      };
      const text = readSelectionWarning(warning);
      assert.ok(text);
      assert.ok(text.includes(message("next.reads.saved", { files: "R1.fq + R2.fq" })));
      assert.ok(text.includes(message("next.libraryMeta.setPrimary")));
      assert.equal(readSelectionWarning({ code: "read_names_unverified" }), message("next.reads.names"));
      assert.equal(readSelectionWarning({ code: "read_identity_unverified" }), message("next.reads.identity"));
    }
    assert.equal(readSelectionWarning({ code: "read_selection", message: "Older message" }), "Older message");
    assert.equal(readSelectionWarning({ code: "other", message: "Other message" }), "Other message");
  } finally {
    setLocale("en");
  }
});

test("unresolved and selected read notes show the change instruction only once", () => {
  const person: Person = {
    id: "sample",
    name: "Sample",
    files: [],
    read_defaults_unresolved: true,
    read_diagnostics: {
      status: "complete_pair",
      selected: ["a_R1.fq", "a_R2.fq"],
      alternative_sets: 2,
      choice: "default",
      warnings: [],
    },
  };
  const notes = readDiagnostics(person);
  assert.equal(notes.length, 2);
  assert.equal(notes.filter((note) => note.includes(message("next.libraryMeta.setPrimary"))).length, 1);
});

test("PacBio choices never suggest the app alignment-default control", () => {
  try {
    for (const locale of Object.keys(languages) as (keyof typeof languages)[]) {
      setLocale(locale);
      for (const file of ["reads.ccs.bam", "reads.SUBREADS.BAM"]) {
        const diagnostic = {
          status: "single_end",
          selected: [file],
          alternative_sets: 1,
          choice: "default",
          warnings: [],
        };
        for (const unresolved of [false, true]) {
          const notes = readDiagnostics({
            id: "sample",
            name: "Sample",
            files: [],
            read_defaults_unresolved: unresolved,
            read_diagnostics: diagnostic,
          });
          assert.ok(notes.some((note) => note.includes(file)));
          assert.ok(notes.some((note) => note.includes("1")));
          assert.ok(notes.every((note) => !note.includes(message("next.libraryMeta.setPrimary"))));
        }
        const warning = readSelectionWarning({
          code: "read_selection",
          details: {
            read_status: "single_end",
            read_choice: "default",
            read_r1: file,
            read_r2: "",
            alternative_sets: 1,
          },
        });
        assert.ok(warning);
        assert.ok(warning.includes(file));
        assert.ok(!warning.includes(message("next.libraryMeta.setPrimary")));
      }
    }
  } finally {
    setLocale("en");
  }
});

test("ambiguous PacBio diagnostics show no alignment-default instruction in any language", () => {
  const diagnostic = {
    status: "ambiguous",
    selected: [],
    alternative_sets: 0,
    choice: "automatic",
    warnings: [],
    pacbio_ambiguity: true,
  };
  try {
    for (const locale of Object.keys(languages) as (keyof typeof languages)[]) {
      setLocale(locale);
      for (const unresolved of [false, true]) {
        assert.deepEqual(
          readDiagnostics({
            id: "sample",
            name: "Sample",
            files: [],
            read_defaults_unresolved: unresolved,
            read_diagnostics: diagnostic,
          }),
          [...(unresolved ? [message("next.reads.unresolved")] : []), message("next.reads.ambiguous")]
        );
      }
    }
  } finally {
    setLocale("en");
  }
});
