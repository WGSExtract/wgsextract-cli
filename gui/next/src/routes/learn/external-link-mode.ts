export type ExternalLinkAction = "window_open" | "docs_link_tab" | "docs_open_host" | "preview_unavailable";

export function resolveExternalLinkAction(context: {
  sampleDerived: boolean;
  hasToken: boolean;
  remote: boolean;
  localDesktop: boolean;
}): ExternalLinkAction {
  const { sampleDerived, hasToken, remote, localDesktop } = context;
  if (!sampleDerived && (!hasToken || remote || !localDesktop)) {
    return "window_open";
  }
  if (sampleDerived && !hasToken && !remote) {
    return "preview_unavailable";
  }
  if (remote || !localDesktop) {
    return "docs_link_tab";
  }
  return "docs_open_host";
}
