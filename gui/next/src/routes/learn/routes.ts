export const lessonPage = Symbol("lesson page");

export function learnLocation(route: string) {
  const [area, page, anchor, ...rest] = route.split("/");
  if (area !== "learn") return null;
  return rest.length || (anchor && !/^[a-z0-9-]+$/.test(anchor))
    ? { page: "not-found", anchor: undefined }
    : { page: page || "index", anchor };
}

export function learnHref(page = "index", anchor?: string) {
  const path = page === "index" ? "learn" : `learn/${page}`;
  return anchor ? `#${path}/${anchor}` : `#${path}`;
}
