<script lang="ts">
  import logo from "../../logo.svg";
  import { loginRemoteAccess, type RemoteSessionInfo } from "../../settings/remote-access-api.ts";
  import { signInText as t } from "../../settings/remote-access-strings.ts";

  let {
    hostName,
    reason,
    onSignedIn,
  }: {
    hostName?: string;
    reason?: "ended" | "disabled";
    onSignedIn: (session: RemoteSessionInfo) => void;
  } = $props();

  let password = $state("");
  let submitting = $state(false);
  let error = $state("");

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (submitting || !password) return;
    submitting = true;
    error = "";
    const outcome = await loginRemoteAccess(password);
    submitting = false;
    if (outcome.ok) {
      password = "";
      onSignedIn(outcome.session);
      return;
    }
    if (outcome.kind === "wrong_password") {
      error = t.wrongPassword;
    } else if (outcome.kind === "rate_limited") {
      const minutes = Math.max(1, Math.ceil((outcome.retryAfterSeconds ?? 60) / 60));
      error = t.rateLimited(minutes);
    } else if (outcome.kind === "disabled") {
      error = t.disabled;
    } else {
      error = t.failed;
    }
  }
</script>

<main id="main" class="remote-signin-shell" tabindex="-1">
  <section class="sheet remote-signin-card" aria-labelledby="remote-signin-title">
    <div class="remote-signin-brand">
      <img src={logo} alt="" width="32" height="32" />
      <h1 id="remote-signin-title">{t.title}</h1>
    </div>
    <p class="remote-signin-sub">
      {hostName ? t.subtitle(hostName) : t.subtitleGeneric}
    </p>
    {#if reason === "disabled"}
      <p class="remote-signin-alert" role="alert">{t.disabled}</p>
    {:else}
      {#if reason === "ended"}
        <p class="remote-signin-status" role="status">{t.sessionEnded}</p>
      {/if}
      <form class="remote-signin-form" onsubmit={(event) => void submit(event)}>
        <label class="remote-signin-field" for="remote-signin-password">
          <span>{t.password}</span>
          <input
            id="remote-signin-password"
            type="password"
            autocomplete="current-password"
            required
            disabled={submitting}
            bind:value={password}
          />
        </label>
        {#if error}
          <p class="remote-signin-alert" role="alert">{error}</p>
        {/if}
        <button class="primary remote-signin-submit" type="submit" disabled={submitting || !password}>
          {submitting ? t.signingIn : t.submit}
        </button>
      </form>
    {/if}
  </section>
</main>

<style>
  .remote-signin-shell {
    height: calc(100dvh - var(--dev-build-bar-height, 0px));
    display: flex;
    flex-direction: column;
    overflow-y: auto;
    padding: 20px 16px;
    background: var(--c-canvas);
    color: var(--c-text);
  }
  .remote-signin-card {
    width: 100%;
    max-width: 400px;
    margin: auto;
    flex-shrink: 0;
    padding: 24px 20px;
    display: grid;
    gap: 16px;
    box-sizing: border-box;
  }
  .remote-signin-brand {
    display: flex;
    align-items: center;
    gap: 12px;
  }
  .remote-signin-brand h1 {
    margin: 0;
    font-size: 22px;
    line-height: 1.25;
  }
  .remote-signin-sub,
  .remote-signin-status,
  .remote-signin-alert {
    margin: 0;
    line-height: 1.5;
    overflow-wrap: anywhere;
  }
  .remote-signin-sub {
    color: var(--c-text-2);
  }
  .remote-signin-alert {
    color: var(--c-danger, #b42318);
    font-weight: 500;
  }
  .remote-signin-form {
    display: grid;
    gap: 14px;
  }
  .remote-signin-field {
    display: grid;
    gap: 6px;
  }
  .remote-signin-field span {
    font-weight: 500;
  }
  .remote-signin-field input {
    width: 100%;
    min-height: 44px;
    padding: 10px 12px;
    box-sizing: border-box;
    font-size: 16px;
  }
  .remote-signin-submit {
    width: 100%;
    min-height: 44px;
    justify-content: center;
  }
</style>
