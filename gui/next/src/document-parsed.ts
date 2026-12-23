/**
 * Resolves in the first task after the document has been parsed.
 *
 * If a stylesheet is loading when parsing ends, WebKit repeats its scroll to the address's #section after every
 * later style change, until the person scrolls. Each repeat takes focus away from the page (#3033). Lazy routes
 * load stylesheets, so they must not start before this resolves.
 */
export function documentParsed(): Promise<void> {
  return new Promise((resolve) => {
    if (document.readyState === "complete") {
      resolve();
      return;
    }
    // WebKit finishes parsing right after the DOMContentLoaded listeners, so continue in a separate task.
    const { port1, port2 } = new MessageChannel();
    port1.onmessage = () => {
      port1.close();
      resolve();
    };
    const parsed = () => port2.postMessage(undefined);
    document.addEventListener("DOMContentLoaded", parsed, { once: true });
    window.addEventListener("load", parsed, { once: true });
  });
}
