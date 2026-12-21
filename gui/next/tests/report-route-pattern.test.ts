import assert from "node:assert/strict";
import test from "node:test";
import { reportRoutePattern } from "../src/settings/report-route-pattern.ts";

test("reportRoutePattern keeps recognized route structures, not people, files, tasks, jobs or query values", () => {
  const cases = [
    ["", "/next"],
    ["people/byron-3zxkr3?name=secret#secret", "/next/people/<person>"],
    ["people/byron-3zxkr3/files/private-genome", "/next/people/<person>/files/<file>"],
    ["files/private-genome", "/next/files/<file>"],
    ["add/byron-3zxkr3", "/next/add/<person>"],
    ["add/file/private-genome", "/next/add/file/<file>"],
    ["add/file", "/next/add/file"],
    ["add", "/next/add"],
    ["tasks/byron-3zxkr3", "/next/tasks/<person>"],
    ["tasks", "/next/tasks"],
    ["task/private-task/byron-3zxkr3/private-genome", "/next/task/<task>/<person>/<file>"],
    ["task/private-task", "/next/task/<task>"],
    ["gene/unassigned/private-genome", "/next/gene/<person>/<file>"],
    ["gene", "/next/gene"],
    ["jobs/private-job", "/next/jobs/<job>"],
    ["settings/network?token=secret", "/next/settings/network"],
    ["programs?tool=secret&from=people/byron-3zxkr3", "/next/programs"],
    ["references/genomes?genome=secret", "/next/references/genomes"],
    ["learn/private-lesson/private-section", "/next/learn/<lesson>/<section>"],
    ["unknown/private-genome?token=secret", "/next/<unknown>"],
    ["people/byron-3zxkr3/files/private-genome/extra", "/next/<unknown>"],
    ["https://host/people/byron-3zxkr3", "/next/<unknown>"],
    ["%3Cscript%3E?secret#secret", "/next/<unknown>"],
  ];
  for (const [route, expected] of cases) assert.equal(reportRoutePattern(route ?? ""), expected, route);
});
