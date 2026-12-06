import { message } from "../../locale.ts";
export const text = {
  get title() {
    return message("next.learn.title");
  },
  get basics() {
    return message("next.learn.basics");
  },
  get glossary() {
    return message("next.learn.glossary");
  },
  get backToLessons() {
    return message("next.learn.backToLessons");
  },
  get lessonNav() {
    return message("next.learn.lessonNav");
  },
  get letters() {
    return message("next.learn.letters");
  },
  get search() {
    return message("next.learn.search");
  },
  get searchExample() {
    return message("next.learn.searchExample");
  },
  count: (found: number, total: number) =>
    found ? message("next.learn.count.with", { found, total }) : message("next.learn.count.without", { found, total }),
  get readLesson() {
    return message("next.learn.readLesson");
  },
  get external() {
    return message("next.learn.external");
  },
  get h600() {
    return message("next.learn.h600");
  },
  get format() {
    return message("next.learn.format");
  },
  get ncbi() {
    return message("next.learn.ncbi");
  },
  position: (number: number, total: number) => message("next.learn.position", { number, total }),
  next: (title: string) => message("next.learn.next", { title }),
  get finish() {
    return message("next.learn.finish");
  },
  get loading() {
    return message("next.learn.loading");
  },
  get loadFailed() {
    return message("next.learn.loadFailed");
  },
  get missing() {
    return message("next.learn.missing");
  },
  get unknownTerm() {
    return message("next.learn.unknownTerm");
  },
  get exampleNote() {
    return message("next.learn.exampleNote");
  },
  get previewDocs() {
    return message("next.learn.previewDocs");
  },
  get linkBlocked() {
    return message("next.learn.linkBlocked");
  },
  get openSettings() {
    return message("next.learn.openSettings");
  },
  get linkFailed() {
    return message("next.learn.linkFailed");
  },
};
