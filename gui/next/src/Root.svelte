<script lang="ts">
  import { onMount } from "svelte";
  import App from "./App.svelte";
  import DevBuildBar from "./components/DevBuildBar.svelte";
  import StateLoading from "./components/StateLoading.svelte";
  import RemoteSignIn from "./routes/access/RemoteSignIn.svelte";
  import {
    isRemoteAccessClient,
    logoutRemoteAccess,
    readClientRemoteAccessStatus,
    type RemoteSessionInfo,
  } from "./settings/remote-access-api.ts";
  import { applyBrowserLocale } from "./settings/language.svelte.ts";
  import { text } from "./strings.ts";

  const remoteClient = isRemoteAccessClient();
  // The sign-in page renders before App, which applies the saved or browser language; show it in the browser's language.
  if (remoteClient) applyBrowserLocale();
  let phase = $state<"loading" | "signin" | "disabled" | "ready">(remoteClient ? "loading" : "ready");
  let hostName = $state<string>();
  let session = $state<RemoteSessionInfo>();
  let reason = $state<"ended" | "disabled">();
  let signingOut = $state(false);
  let signOutError = $state(false);

  function safeNextPath(raw: string | null): string {
    if (!raw || !raw.startsWith("/") || raw.startsWith("//") || raw.includes("\\")) return "/next/";
    try {
      const url = new URL(raw, location.origin);
      if (url.origin !== location.origin) return "/next/";
      if (url.pathname === "/next") return `/next/${url.search}`;
      if (url.pathname.startsWith("/next/") && !url.pathname.startsWith("/next/assets/")) {
        return `${url.pathname}${url.search}`;
      }
    } catch {
      /* Fall back to the Library root. */
    }
    return "/next/";
  }

  function restoreRequestedPath() {
    if (location.pathname === "/next") {
      history.replaceState(history.state, "", `/next/${location.search}`);
      return;
    }
    if (location.pathname.startsWith("/next/") && !location.pathname.startsWith("/next/assets/")) return;
    const requested = new URLSearchParams(location.search).get("next");
    history.replaceState(null, "", safeNextPath(requested));
  }

  async function checkStatus(signal?: AbortSignal) {
    try {
      const result = await readClientRemoteAccessStatus(signal);
      if (signal?.aborted) return;
      if ("disabled" in result) {
        session = undefined;
        reason = "disabled";
        phase = "disabled";
        return;
      }
      hostName = result.hostName;
      if (result.authenticated && result.session) {
        restoreRequestedPath();
        session = result.session;
        reason = undefined;
        phase = "ready";
      } else {
        session = undefined;
        phase = "signin";
      }
    } catch {
      if (!signal?.aborted) {
        session = undefined;
        phase = "signin";
      }
    }
  }

  onMount(() => {
    if (!remoteClient) return;
    const controller = new AbortController();
    void checkStatus(controller.signal);
    return () => controller.abort();
  });

  function signedIn(nextSession: RemoteSessionInfo) {
    restoreRequestedPath();
    session = nextSession;
    reason = undefined;
    signOutError = false;
    phase = "ready";
  }

  async function signOut(ended = false) {
    if (ended) {
      signingOut = false;
      signOutError = false;
      session = undefined;
      reason = "ended";
      phase = "signin";
      return;
    }
    if (signingOut) return;
    signingOut = true;
    signOutError = false;
    try {
      await logoutRemoteAccess();
      session = undefined;
      reason = undefined;
      phase = "signin";
    } catch {
      signOutError = true;
    } finally {
      signingOut = false;
    }
  }
</script>

{#if !remoteClient}
  <App />
{:else if phase === "loading"}
  <main id="main" class="remote-loading-shell" tabindex="-1"><StateLoading label={text.loading} /></main>
{:else if phase === "ready" && session}
  <App
    remoteSession={session}
    remoteSignOut={{ signOut: (ended?: boolean) => void signOut(ended), busy: signingOut, error: signOutError }}
  />
{:else}
  <RemoteSignIn {hostName} {reason} onSignedIn={signedIn} />
{/if}
{#if __WGSE_DEV_BUILD__}
  <DevBuildBar info={__WGSE_DEV_BUILD__} />
{/if}

<style>
  .remote-loading-shell {
    height: calc(100dvh - var(--dev-build-bar-height, 0px));
    overflow-y: auto;
  }
</style>
