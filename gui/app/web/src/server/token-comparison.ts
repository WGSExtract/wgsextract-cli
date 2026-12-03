import { timingSafeEqual } from "node:crypto";

export function tokenMatches(value: string | string[] | undefined, expected: string) {
    if (typeof value !== "string") {
        return false;
    }
    const actual = Buffer.from(value);
    const wanted = Buffer.from(expected);
    return actual.length === wanted.length && timingSafeEqual(actual, wanted);
}
