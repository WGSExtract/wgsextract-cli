import { formatList, message, plural } from "../locale.ts";
import type { FileKind } from "./registry.ts";

export const taskText = {
  get intro() {
    return message("next.tasks.intro");
  },
  forPerson: (name: string) => message("next.tasks.forPerson", { name }),
  get personIntro() {
    return message("next.tasks.personIntro");
  },
  get showAll() {
    return message("next.tasks.showAll");
  },
  otherTasks: (count: number) =>
    plural({ one: "next.tasks.otherTasks.one", other: "next.tasks.otherTasks.other" }, count),
  get search() {
    return message("next.tasks.search");
  },
  get searchPlaceholder() {
    return message("next.tasks.searchPlaceholder");
  },
  get noMatch() {
    return message("next.tasks.noMatch");
  },
  get noPersonTasks() {
    return message("next.tasks.noPersonTasks");
  },
  get backToTasks() {
    return message("next.tasks.backToTasks");
  },
  get allOptions() {
    return message("next.tasks.allOptions");
  },
  get fewerOptions() {
    return message("next.tasks.fewerOptions");
  },
  get chooseTool() {
    return message("next.tasks.chooseTool");
  },
  get notFound() {
    return message("next.tasks.notFound");
  },
  get notFoundHelp() {
    return message("next.tasks.notFoundHelp");
  },
  moreFor: (name: string) => message("next.tasks.moreFor", { name }),
  uses: (kinds: readonly FileKind[]) =>
    message("next.tasks.uses", {
      kinds: formatList(
        kinds.map((kind) => (kind === "GVCF" ? "gVCF" : kind)),
        { type: "disjunction" }
      ),
    }),
  get severalPeople() {
    return message("next.tasks.severalPeople");
  },
  get healthTitle() {
    return message("next.tasks.health.title");
  },
  get healthBody() {
    return message("next.tasks.health.body");
  },
  get healthOnce() {
    return message("next.tasks.health.once");
  },
  get healthAcknowledge() {
    return message("next.tasks.health.acknowledge");
  },
};
