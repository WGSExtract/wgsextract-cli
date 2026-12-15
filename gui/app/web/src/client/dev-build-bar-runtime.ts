import {
  DEV_BUILD_AGE_REFRESH_MS,
  formatDevBuildLeft,
  formatDevBuildRight,
  formatDevBuildTooltip,
  type DevBuildInfo,
} from "../../../shared/dev-build-bar.js";

export function mountDevBuildBar(
  info: DevBuildInfo,
  doc: Document = document,
  now: () => number = Date.now,
): () => void {
  doc.querySelector<HTMLElement>('[data-testid="dev-build-bar"]')?.remove();

  const bar = doc.createElement("div");
  bar.className = "dev-build-bar";
  bar.dataset.testid = "dev-build-bar";
  bar.setAttribute("dir", "ltr");
  bar.setAttribute("role", "status");
  bar.setAttribute("aria-label", "Development build info");
  bar.title = formatDevBuildTooltip(info);

  const left = doc.createElement("span");
  left.className = "dev-build-bar-left";
  left.textContent = formatDevBuildLeft(info);

  const right = doc.createElement("span");
  right.className = "dev-build-bar-right";
  const updateRight = () => {
    right.textContent = formatDevBuildRight(info, now());
  };
  updateRight();

  bar.append(left, right);
  doc.body.append(bar);

  const timer = setInterval(updateRight, DEV_BUILD_AGE_REFRESH_MS);
  return () => {
    clearInterval(timer);
    bar.remove();
  };
}
