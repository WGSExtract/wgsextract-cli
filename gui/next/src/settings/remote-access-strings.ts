import { message } from "../locale.ts";

export const remoteAccessText = {
  get title() {
    return message("next.settings.remoteAccess.title");
  },
  get allow() {
    return message("next.settings.remoteAccess.allow");
  },
  get allowHelp() {
    return message("next.settings.remoteAccess.allowHelp");
  },
  get password() {
    return message("next.settings.remoteAccess.password");
  },
  get newPassword() {
    return message("next.settings.remoteAccess.newPassword");
  },
  get confirmPassword() {
    return message("next.settings.remoteAccess.confirmPassword");
  },
  passwordHint: (min: number, max: number) => message("next.settings.remoteAccess.passwordHint", { min, max }),
  get enableAction() {
    return message("next.settings.remoteAccess.enableAction");
  },
  get changePassword() {
    return message("next.settings.remoteAccess.changePassword");
  },
  get savePassword() {
    return message("next.settings.remoteAccess.savePassword");
  },
  passwordTooShort: (min: number) => message("next.settings.remoteAccess.passwordTooShort", { min }),
  passwordTooLong: (max: number) => message("next.settings.remoteAccess.passwordTooLong", { max }),
  get passwordMismatch() {
    return message("next.settings.remoteAccess.passwordMismatch");
  },
  get enabledNotice() {
    return message("next.settings.remoteAccess.enabledNotice");
  },
  get disabledNotice() {
    return message("next.settings.remoteAccess.disabledNotice");
  },
  get passwordChangedNotice() {
    return message("next.settings.remoteAccess.passwordChangedNotice");
  },
  get sessionsTitle() {
    return message("next.settings.remoteAccess.sessionsTitle");
  },
  get noSessions() {
    return message("next.settings.remoteAccess.noSessions");
  },
  lastSeen: (time: string) => message("next.settings.remoteAccess.lastSeen", { time }),
  get signOut() {
    return message("next.settings.remoteAccess.signOut");
  },
  signOutDevice: (device: string) => message("next.settings.remoteAccess.signOutDevice", { device }),
  get signOutAll() {
    return message("next.settings.remoteAccess.signOutAll");
  },
  get signedOutNotice() {
    return message("next.settings.remoteAccess.signedOutNotice");
  },
  get signedOutAllNotice() {
    return message("next.settings.remoteAccess.signedOutAllNotice");
  },
  get loadError() {
    return message("next.settings.remoteAccess.loadError");
  },
  get saveError() {
    return message("next.settings.remoteAccess.saveError");
  },
  get rollbackFailed() {
    return message("next.settings.remoteAccess.rollbackFailed");
  },
  get rolledBackOff() {
    return message("next.settings.remoteAccess.rolledBackOff");
  },
  get rollbackTargetChanged() {
    return message("next.settings.remoteAccess.rollbackTargetChanged");
  },
  get sessionsUnreadable() {
    return message("next.settings.remoteAccess.sessionsUnreadable");
  },
  get pendingSignOuts() {
    return message("next.settings.remoteAccess.pendingSignOuts");
  },
  get desktopOnly() {
    return message("next.settings.remoteAccess.desktopOnly");
  },
  get activeSessionTitle() {
    return message("next.settings.remoteAccess.activeSessionTitle");
  },
  get activeSessionBody() {
    return message("next.settings.remoteAccess.activeSessionBody");
  },
  get connectTitle() {
    return message("next.settings.remoteAccess.connectTitle");
  },
  get connectHelp() {
    return message("next.settings.remoteAccess.connectHelp");
  },
  get urlKindTailscale() {
    return message("next.settings.remoteAccess.urlKindTailscale");
  },
  get urlKindLan() {
    return message("next.settings.remoteAccess.urlKindLan");
  },
  get urlKindHostname() {
    return message("next.settings.remoteAccess.urlKindHostname");
  },
  get copyUrl() {
    return message("next.settings.remoteAccess.copyUrl");
  },
  get copiedUrl() {
    return message("next.settings.remoteAccess.copiedUrl");
  },
  get tlsActive() {
    return message("next.settings.remoteAccess.tlsActive");
  },
  get tlsError() {
    return message("next.settings.remoteAccess.tlsError");
  },
  get httpWarning() {
    return message("next.settings.remoteAccess.httpWarning");
  },
  get noUrls() {
    return message("next.settings.remoteAccess.noUrls");
  },
  get listenerError() {
    return message("next.settings.remoteAccess.listenerError");
  },
};

export const signInText = {
  get title() {
    return message("next.remoteSignIn.title");
  },
  subtitle: (host: string) => message("next.remoteSignIn.subtitle", { host }),
  get subtitleGeneric() {
    return message("next.remoteSignIn.subtitleGeneric");
  },
  get password() {
    return message("next.remoteSignIn.password");
  },
  get submit() {
    return message("next.remoteSignIn.submit");
  },
  get signingIn() {
    return message("next.remoteSignIn.signingIn");
  },
  get wrongPassword() {
    return message("next.remoteSignIn.wrongPassword");
  },
  rateLimited: (minutes: number) => message("next.remoteSignIn.rateLimited", { minutes }),
  get disabled() {
    return message("next.remoteSignIn.disabled");
  },
  get failed() {
    return message("next.remoteSignIn.failed");
  },
  get sessionEnded() {
    return message("next.remoteSignIn.sessionEnded");
  },
  get signOut() {
    return message("next.remoteSignIn.signOut");
  },
  get signOutFailed() {
    return message("next.remoteSignIn.signOutFailed");
  },
};
