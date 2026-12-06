<script lang="ts">
  import { onMount } from "svelte";
  import App from "./App.svelte";
  import StateLoading from "./components/StateLoading.svelte";
  import RemoteSignIn from "./routes/access/RemoteSignIn.svelte";
  import {
    isRemoteAccessClient,
    logoutRemoteAccess,
    readClientRemoteAccessStatus,
    type RemoteSessionInfo,
  } from "./settings/remote-access-api.ts";
  import { text } from "./strings.ts";

  const remoteClient = isRemoteAccessClient();
  let phase = $state<"loading" | "signin" | "disabled" | "ready">(remoteClient ? "loading" : "ready");
  let hostName = $state<string>();
  let session = $state<RemoteSessionInfo>();
  let reason = $state<"ended" | "disabled">();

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
    session = nextSession;
    reason = undefined;
    phase = "ready";
  }

  async function signOut(ended = false) {
    if (!ended) await logoutRemoteAccess();
    session = undefined;
    reason = ended ? "ended" : undefined;
    phase = "signin";
  }
</script>

{#if !remoteClient}
  <App />
{:else if phase === "loading"}
  <main id="main" tabindex="-1"><StateLoading label={text.loading} /></main>
{:else if phase === "ready" && session}
  <App remoteSession={session} onSignOut={(ended?: boolean) => void signOut(ended)} />
{:else}
  <RemoteSignIn {hostName} {reason} onSignedIn={signedIn} />
{/if}
