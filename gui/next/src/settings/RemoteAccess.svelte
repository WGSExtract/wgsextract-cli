<script lang="ts">
  import { onMount } from "svelte";
  import { formatDate } from "../locale.ts";
  import { pollWhileVisible } from "../poll-visible.ts";
  import { text as shellText } from "../strings.ts";
  import { settingsText } from "./strings.ts";
  import {
    MAX_REMOTE_PASSWORD_LENGTH,
    MIN_REMOTE_PASSWORD_LENGTH,
    readDesktopRemoteAccessStatus,
    RemoteAccessConfigError,
    revokeRemoteSession,
    updateRemoteAccessConfig,
    type RemoteAccessUrl,
    type RemoteSessionInfo,
  } from "./remote-access-api.ts";
  import { remoteAccessText as t } from "./remote-access-strings.ts";

  let loading = $state(true);
  let loaded = $state(false);
  let loadFailed = $state(false);
  let enabled = $state(false);
  let sessions = $state<RemoteSessionInfo[]>([]);
  // A sign-out the server couldn't save yet; it stays shown and retryable until Sign out all saves it.
  let pendingRevocations = $state(false);
  // The server can't read its signed-in devices file, so devices in it aren't listed; Sign out all empties it.
  let sessionsUnreadable = $state(false);
  let remoteListening = $state(false);
  let remoteUrls = $state<RemoteAccessUrl[]>([]);
  let remoteTLS = $state(false);
  let remoteErrorCode = $state("");
  let remoteError = $state("");
  let copiedUrl = $state("");
  let formMode = $state<"none" | "enable" | "change">("none");
  let password = $state("");
  let confirm = $state("");
  let busy = $state(false);
  let statusNotice = $state("");
  let errorMessage = $state("");
  // How often the signed-in device list refreshes while remote access is on.
  const SESSION_REFRESH_MS = 10_000;
  // Bumped by every change this page makes, so a slower background refresh can't overwrite its result.
  let statusChanges = 0;

  function applyStatus(data: {
    enabled: boolean;
    sessions: RemoteSessionInfo[];
    pendingRevocations?: boolean;
    sessionsUnreadable?: boolean;
    remoteListening?: boolean;
    remoteUrls?: RemoteAccessUrl[];
    remoteTLS?: boolean;
    remoteErrorCode?: string;
    remoteError?: string;
  }) {
    loaded = true;
    enabled = data.enabled;
    sessions = data.sessions;
    pendingRevocations = data.pendingRevocations ?? false;
    sessionsUnreadable = data.sessionsUnreadable ?? false;
    remoteListening = data.remoteListening ?? false;
    remoteUrls = data.remoteUrls ?? [];
    remoteTLS = data.remoteTLS ?? false;
    remoteErrorCode = data.remoteErrorCode ?? "";
    remoteError = data.remoteError ?? "";
  }

  let mountController: AbortController | undefined;
  let loadController: AbortController | undefined;

  async function refresh(signal?: AbortSignal, options?: { showLoading?: boolean }) {
    if (options?.showLoading) {
      loading = true;
    }
    try {
      const data = await readDesktopRemoteAccessStatus(signal);
      if (!signal?.aborted) {
        applyStatus(data);
        loadFailed = false;
        if (options?.showLoading) errorMessage = "";
      }
    } catch {
      if (!signal?.aborted) {
        loaded = false;
        loadFailed = true;
        formMode = "none";
        password = "";
        confirm = "";
      }
    } finally {
      if (!signal?.aborted) loading = false;
    }
  }

  function retryLoad() {
    loadController?.abort();
    const controller = (loadController = new AbortController());
    void refresh(controller.signal, { showLoading: true });
  }

  onMount(() => {
    mountController = new AbortController();
    retryLoad();
    return () => {
      mountController?.abort();
      loadController?.abort();
    };
  });

  // Other devices sign in while this page is open; keep the list current so they can be signed out.
  $effect(() => {
    if (!enabled || !loaded || loadFailed) return;
    const controller = new AbortController();
    const stop = pollWhileVisible(
      async (signal) => {
        if (busy) return SESSION_REFRESH_MS;
        const changes = statusChanges;
        try {
          const data = await readDesktopRemoteAccessStatus(signal);
          if (!signal.aborted && !busy && changes === statusChanges) applyStatus(data);
        } catch {
          /* Ignore transient background poll errors; retry on the next visible interval. */
        }
        return SESSION_REFRESH_MS;
      },
      SESSION_REFRESH_MS,
      { signal: controller.signal, immediate: false }
    );
    return () => {
      stop();
      controller.abort();
    };
  });

  function beginChange() {
    loadController?.abort();
    busy = true;
    statusChanges += 1;
  }

  function configErrorMessage(error: unknown): string {
    const code = error instanceof RemoteAccessConfigError ? error.code : undefined;
    if (code === "remote_tls_invalid") return t.tlsError;
    if (code === "password_too_short") return t.passwordTooShort(MIN_REMOTE_PASSWORD_LENGTH);
    if (code === "password_too_long") return t.passwordTooLong(MAX_REMOTE_PASSWORD_LENGTH);
    if (code === "remote_access_rollback_failed") return t.rollbackFailed;
    if (code === "remote_access_rolled_back_off") return t.rolledBackOff;
    if (code === "remote_access_rollback_target_changed") return t.rollbackTargetChanged;
    return t.saveError;
  }

  function clearForm() {
    formMode = "none";
    password = "";
    confirm = "";
    errorMessage = "";
  }

  async function toggleAllow(event: Event & { currentTarget: HTMLInputElement }) {
    const input = event.currentTarget;
    const wantEnabled = input.checked;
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
    beginChange();
    try {
      const result = await updateRemoteAccessConfig({ action: "disable" });
      applyStatus(result);
      clearForm();
      statusNotice = t.disabledNotice;
    } catch {
      input.checked = enabled;
      errorMessage = t.saveError;
      await refresh(mountController?.signal);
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
    if (password.length > MAX_REMOTE_PASSWORD_LENGTH) {
      errorMessage = t.passwordTooLong(MAX_REMOTE_PASSWORD_LENGTH);
      return;
    }
    if (password !== confirm) {
      errorMessage = t.passwordMismatch;
      return;
    }
    beginChange();
    try {
      const action = formMode === "enable" ? "enable" : "change_password";
      const result = await updateRemoteAccessConfig({ action, password });
      applyStatus(result);
      const notice = action === "enable" ? t.enabledNotice : t.passwordChangedNotice;
      clearForm();
      statusNotice = notice;
    } catch (error) {
      errorMessage = configErrorMessage(error);
      // A failed change may have rolled remote access back or off; show what is saved now.
      await refresh(mountController?.signal);
    } finally {
      busy = false;
    }
  }

  function urlKindLabel(kind: RemoteAccessUrl["kind"]): string {
    if (kind === "tailscale") return t.urlKindTailscale;
    if (kind === "lan") return t.urlKindLan;
    return t.urlKindHostname;
  }

  async function copyAddress(url: string) {
    try {
      await navigator.clipboard?.writeText(url);
      copiedUrl = url;
    } catch {
      copiedUrl = "";
    }
  }

  async function signOutOne(id: string) {
    if (busy) return;
    beginChange();
    statusNotice = "";
    errorMessage = "";
    try {
      const result = await revokeRemoteSession({ id });
      sessions = result.sessions;
      pendingRevocations = result.pendingRevocations ?? false;
      sessionsUnreadable = result.sessionsUnreadable ?? false;
      statusNotice = t.signedOutNotice;
    } catch {
      errorMessage = t.saveError;
      // The device may be signed out here without the sign-out saved; show the pending state to retry.
      await refresh(mountController?.signal);
    } finally {
      busy = false;
    }
  }

  async function signOutAll() {
    if (busy) return;
    beginChange();
    statusNotice = "";
    errorMessage = "";
    try {
      const result = await revokeRemoteSession({ all: true });
      sessions = result.sessions;
      pendingRevocations = result.pendingRevocations ?? false;
      sessionsUnreadable = result.sessionsUnreadable ?? false;
      statusNotice = t.signedOutAllNotice;
    } catch {
      errorMessage = t.saveError;
      await refresh(mountController?.signal);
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
  <div class="settings-rows">
    {#if loadFailed}
      {#if errorMessage}<p role="alert">{errorMessage}</p>{/if}
      <p role="alert">{t.loadError}</p>
      <div class="utility-actions">
        <button class="utility-button" type="button" disabled={loading} onclick={retryLoad}>
          {shellText.retry}
        </button>
      </div>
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
          <p class="remote-hint">{t.passwordHint(MIN_REMOTE_PASSWORD_LENGTH, MAX_REMOTE_PASSWORD_LENGTH)}</p>
          <label class="remote-input-row" for="remote-access-password">
            <span>{formMode === "enable" ? t.password : t.newPassword}</span>
            <input
              id="remote-access-password"
              type="password"
              autocomplete="new-password"
              minlength={MIN_REMOTE_PASSWORD_LENGTH}
              maxlength={MAX_REMOTE_PASSWORD_LENGTH}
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
              maxlength={MAX_REMOTE_PASSWORD_LENGTH}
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
        <div class="remote-connect">
          <h3>{t.connectTitle}</h3>
          <p class="remote-hint">{t.connectHelp}</p>
          {#if remoteError || !remoteListening}
            <p role="alert" class="remote-warning">
              {remoteErrorCode === "remote_tls_invalid" ? t.tlsError : t.listenerError}
            </p>
          {:else if remoteUrls.length > 0}
            <ul class="remote-url-list">
              {#each remoteUrls as entry (entry.url)}
                <li class="remote-url-row">
                  <div class="remote-url-info">
                    <code>{entry.url}</code>
                    <small>{urlKindLabel(entry.kind)}</small>
                  </div>
                  <button class="utility-button" type="button" onclick={() => void copyAddress(entry.url)}>
                    {copiedUrl === entry.url ? t.copiedUrl : t.copyUrl}
                  </button>
                </li>
              {/each}
            </ul>
          {:else}
            <p class="remote-empty">{t.noUrls}</p>
          {/if}
          {#if remoteTLS}
            <p class="remote-hint" role="note">{t.tlsActive}</p>
          {:else if remoteListening}
            <p class="remote-warning" role="note">{t.httpWarning}</p>
          {/if}
        </div>
      {/if}

      {#if enabled || pendingRevocations}
        <div class="remote-sessions">
          <div class="remote-sessions-head">
            <h3>{t.sessionsTitle}</h3>
            {#if sessions.length > 1 || pendingRevocations || sessionsUnreadable}
              <button class="utility-button" type="button" disabled={busy} onclick={() => void signOutAll()}>
                {t.signOutAll}
              </button>
            {/if}
          </div>
          {#if pendingRevocations}
            <p role="alert" class="remote-warning">{t.pendingSignOuts}</p>
          {/if}
          {#if sessionsUnreadable}
            <p role="alert" class="remote-warning">{t.sessionsUnreadable}</p>
          {:else if sessions.length === 0}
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
  .remote-connect,
  .remote-sessions {
    display: grid;
    gap: 10px;
    padding-top: 12px;
    border-top: 1px solid var(--c-border);
  }
  .remote-connect h3,
  .remote-sessions-head h3 {
    margin: 0;
    font-size: 16px;
  }
  .remote-url-list {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    gap: 8px;
  }
  .remote-url-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    padding: 8px 10px;
    border: 1px solid var(--c-border);
    border-radius: 8px;
  }
  .remote-url-info {
    display: grid;
    gap: 2px;
    min-width: 0;
  }
  .remote-url-info code {
    overflow-wrap: anywhere;
    font-size: 14px;
  }
  .remote-url-info small {
    color: var(--c-text-2);
  }
  .remote-warning {
    margin: 0;
    padding: 10px 12px;
    border-radius: 8px;
    border: 1px solid var(--c-warn-border, var(--c-border));
    background: var(--c-warn-bg, var(--c-surface-2, transparent));
    color: var(--c-text);
    font-size: 13px;
    line-height: 1.45;
  }
  .remote-sessions-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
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
