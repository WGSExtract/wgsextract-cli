import type { Person } from "../library.ts";
import type { PickedSource } from "./multi-sources.ts";

const selfRole = /^(?:self|me)$/i;
const parentRoles = {
  father: /^(?:father|dad|paternal parent)(?: of (.+))?$/i,
  mother: /^(?:mother|mom|mum|maternal parent)(?: of (.+))?$/i,
};
const label = (person: Person) => person.relationship?.trim() ?? "";

export function libraryPedigree(people: readonly Person[], selected: readonly PickedSource[]) {
  const active = people.filter(({ removed }) => !removed);
  const self = active.filter((person) => selfRole.test(label(person)));
  const position = (id: string) => selected.findIndex(({ person }) => person?.id === id) + 1;
  const parentOf = (child: Person, role: keyof typeof parentRoles) => {
    const matches = active.filter((person) => {
      if (person.id === child.id) return false;
      const match = parentRoles[role].exec(label(person));
      if (!match) return false;
      const target = match[1]?.toLowerCase();
      return target
        ? child.name.toLowerCase() === target && active.filter(({ name }) => name.toLowerCase() === target).length === 1
        : self.length === 1 && self[0]?.id === child.id;
    });
    return matches.length === 1 && matches[0] ? position(matches[0].id) : 0;
  };
  return selected.flatMap(({ person, file }, index) => {
    if (!person || !file) return [];
    const sample = index + 1;
    const father = parentOf(person, "father");
    const mother = parentOf(person, "mother");
    const recorded = file.sex?.trim().toLowerCase();
    const sex = recorded === "male" ? 1 : recorded === "female" ? 2 : 0;
    return [
      {
        name: person.name,
        father: selected[father - 1]?.person?.name,
        mother: selected[mother - 1]?.person?.name,
        sex,
        record: [sample, father, mother, sex].join(","),
      },
    ];
  });
}
