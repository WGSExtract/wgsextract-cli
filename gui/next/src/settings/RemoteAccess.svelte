<script lang="ts">
  import { onMount } from "svelte";
  import { formatDate } from "../locale.ts";
  import { settingsText } from "./strings.ts";
  import {
    MIN_REMOTE_PASSWORD_LENGTH,
    readDesktopRemoteAccessStatus,
    revokeRemoteSession,
    updateRemoteAccessConfig,
    type RemoteSessionInfo,
  } from "./remote-access-api.ts";
  import { remoteAccessText as t } from "./remote-access-strings.ts";

  let loading = $state(true);
  let loadFailed = $state(false);
  let enabled = $state(false);
  let sessions = $state<RemoteSessionInfo[]>([]);
  let formMode = $state<"none" | "enable" | "change">("none");
  let password = $state("");
  let confirm = $state("");
  let busy = $state(false);
  let statusNotice = $state("");
  let errorMessage = $state("");

  async function refresh(signal?: AbortSignal) {
    loadFailed = false;
    try {
      const data = await readDesktopRemoteAccessStatus(signal);
      enabled = data.enabled;
      sessions = data.sessions;
    } catch {
      if (!signal?.aborted) loadFailed = true;
    } finally {
      if (!signal?.aborted) loading = false;
    }
  }

  onMount(() => {
    const controller = new AbortController();
    void refresh(controller.signal);
    return () => controller.abort();
  });

  function clearForm() {
    formMode = "none";
    password = "";
    confirm = "";
    errorMessage = "";
  }

  async function toggleAllow(event: Event & { currentTarget: HTMLInputElement }) {
    const wantEnabled = event.currentTarget.checked;
    statusNotice = "";
    errorMessage = "";
    if (wantEnabled) {
      // Keep the switch checked visually only while the setup form is open; server turns on after password submit.
      formMode = "enable";
      password = "";
      confirm = "";
      return;
    }
    if (!enabled) {
      clearForm();
      return;
    }
    busy = true;
    try {
      const result = await updateRemoteAccessConfig({ action: "disable" });
      enabled = result.enabled;
      sessions = result.sessions;
      clearForm();
      statusNotice = t.disabledNotice;
    } catch {
      event.currentTarget.checked = enabled;
      errorMessage = t.saveError;
    } finally {
      busy = false;
    }
  }

  async function submitPassword(event: SubmitEvent) {
    event.preventDefault();
    if (busy || formMode === "none") return;
    statusNotice = "";
    errorMessage = "";
    if (password.length < MIN_REMOTE_PASSWORD_LENGTH) {
      errorMessage = t.passwordTooShort(MIN_REMOTE_PASSWORD_LENGTH);
      return;
    }
    if (password !== confirm) {
      errorMessage = t.passwordMismatch;
      return;
    }
    busy = true;
    try {
      const action = formMode === "enable" ? "enable" : "change_password";
      const result = await updateRemoteAccessConfig({ action, password });
      enabled = result.enabled;
      sessions = result.sessions;
      const notice = action === "enable" ? t.enabledNotice : t.passwordChangedNotice;
      clearForm();
      statusNotice = notice;
    } catch {
      errorMessage = t.saveError;
    } finally {
      busy = false;
    }
  }

  async function signOutOne(id: string) {
    if (busy) return;
    busy = true;
    statusNotice = "";
    errorMessage = "";
    try {
      const result = await revokeRemoteSession({ id });
      sessions = result.sessions;
      statusNotice = t.signedOutNotice;
    } catch {
      errorMessage = t.saveError;
    } finally {
      busy = false;
    }
  }

  async function signOutAll() {
    if (busy) return;
    busy = true;
    statusNotice = "";
    errorMessage = "";
    try {
      const result = await revokeRemoteSession({ all: true });
      sessions = result.sessions;
      statusNotice = t.signedOutAllNotice;
    } catch {
      errorMessage = t.saveError;
    } finally {
      busy = false;
    }
  }

  function formatSeen(iso: string): string {
    const ms = Date.parse(iso);
    if (!Number.isFinite(ms)) return iso;
    return formatDate(new Date(ms), { dateStyle: "medium", timeStyle: "short" });
  }
</script>

<section class="utility-section" aria-labelledby="remote-access-title">
  <h2 id="remote-access-title">{t.title}</h2>
  <div class="utility-sheet utility-pad remote-access-card">
    {#if loadFailed}
      <p role="alert">{t.loadError}</p>
    {:else}
      <label class="utility-field" for="remote-access-allow">
        <span>{t.allow}<small>{t.allowHelp}</small></span>
        <input
          class="ui-switch"
          id="remote-access-allow"
          type="checkbox"
          checked={enabled || formMode === "enable"}
          disabled={loading || busy}
          onchange={(event) => void toggleAllow(event)}
        />
      </label>

      {#if formMode !== "none"}
        <form class="remote-password-form" onsubmit={(event) => void submitPassword(event)}>
          <p class="remote-hint">{t.passwordHint(MIN_REMOTE_PASSWORD_LENGTH)}</p>
          <label class="remote-input-row" for="remote-access-password">
            <span>{formMode === "enable" ? t.password : t.newPassword}</span>
            <input
              id="remote-access-password"
              type="password"
              autocomplete="new-password"
              minlength={MIN_REMOTE_PASSWORD_LENGTH}
              required
              disabled={busy}
              bind:value={password}
            />
          </label>
          <label class="remote-input-row" for="remote-access-confirm">
            <span>{t.confirmPassword}</span>
            <input
              id="remote-access-confirm"
              type="password"
              autocomplete="new-password"
              minlength={MIN_REMOTE_PASSWORD_LENGTH}
              required
              disabled={busy}
              bind:value={confirm}
            />
          </label>
          <div class="utility-actions">
            <button class="primary" type="submit" disabled={busy}>
              {formMode === "enable" ? t.enableAction : t.savePassword}
            </button>
            <button class="utility-button" type="button" disabled={busy} onclick={clearForm}>
              {settingsText.cancel}
            </button>
          </div>
        </form>
      {:else if enabled}
        <div class="utility-actions">
          <button
            class="utility-button"
            type="button"
            disabled={busy}
            onclick={() => {
              statusNotice = "";
              errorMessage = "";
              formMode = "change";
              password = "";
              confirm = "";
            }}
          >
            {t.changePassword}
          </button>
        </div>
      {/if}

      {#if statusNotice}<p role="status" class="remote-notice">{statusNotice}</p>{/if}
      {#if errorMessage}<p role="alert" class="remote-notice">{errorMessage}</p>{/if}

      {#if enabled}
        <div class="remote-sessions">
          <div class="remote-sessions-head">
            <h3>{t.sessionsTitle}</h3>
            {#if sessions.length > 1}
              <button class="utility-button" type="button" disabled={busy} onclick={() => void signOutAll()}>
                {t.signOutAll}
              </button>
            {/if}
          </div>
          {#if sessions.length === 0}
            <p class="remote-empty">{t.noSessions}</p>
          {:else}
            <ul class="remote-session-list">
              {#each sessions as session (session.id)}
                <li class="remote-session-row">
                  <div>
                    <strong>{session.device}</strong>
                    <small>{t.lastSeen(formatSeen(session.lastSeenAt))}</small>
                  </div>
                  <button
                    class="utility-button"
                    type="button"
                    disabled={busy}
                    aria-label={t.signOutDevice(session.device)}
                    onclick={() => void signOutOne(session.id)}
                  >
                    {t.signOut}
                  </button>
                </li>
              {/each}
            </ul>
          {/if}
        </div>
      {/if}
    {/if}
  </div>
</section>

<style>
  .remote-access-card {
    display: grid;
    gap: 14px;
  }
  .remote-password-form {
    display: grid;
    gap: 12px;
    padding-top: 10px;
    border-top: 1px solid var(--c-border);
  }
  .remote-hint,
  .remote-empty,
  .remote-notice {
    margin: 0;
    color: var(--c-text-2);
  }
  .remote-input-row {
    display: grid;
    gap: 6px;
    max-width: 340px;
  }
  .remote-input-row span {
    font-weight: 500;
  }
  .remote-sessions {
    display: grid;
    gap: 10px;
    padding-top: 12px;
    border-top: 1px solid var(--c-border);
  }
  .remote-sessions-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
  }
  .remote-sessions-head h3 {
    margin: 0;
    font-size: 16px;
  }
  .remote-session-list {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    gap: 8px;
  }
  .remote-session-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    padding: 8px 0;
    border-top: 1px solid var(--c-border);
  }
  .remote-session-row:first-child {
    border-top: 0;
    padding-top: 0;
  }
  .remote-session-row div {
    display: grid;
    gap: 2px;
  }
  .remote-session-row small {
    color: var(--c-text-2);
  }
</style>
