import { message } from "../../locale.ts";
export const accessText = {
  viewer: {
    get title() {
      return message("next.access.viewer.title");
    },
    get intro() {
      return message("next.access.viewer.intro");
    },
    get demo() {
      return message("next.access.viewer.demo");
    },
    get readTitle() {
      return message("next.access.viewer.readTitle");
    },
    get read() {
      return message("next.access.viewer.read");
    },
    get controls() {
      return message("next.access.viewer.controls");
    },
    get readsLesson() {
      return message("next.access.viewer.readsLesson");
    },
    get data() {
      return message("next.access.viewer.data");
    },
    get tracks() {
      return message("next.access.viewer.tracks");
    },
    get noTracks() {
      return message("next.access.viewer.noTracks");
    },
    get choose() {
      return message("next.access.viewer.choose");
    },
    get loading() {
      return message("next.access.viewer.loading");
    },
    get local() {
      return message("next.access.viewer.local");
    },
    get reference() {
      return message("next.access.viewer.reference");
    },
    get person() {
      return message("next.access.viewer.person");
    },
    get presets() {
      return message("next.access.viewer.presets");
    },
    get startPosition() {
      return message("next.access.viewer.startPosition");
    },
    get showTrack() {
      return message("next.access.viewer.showTrack");
    },
    get locus() {
      return message("next.access.viewer.locus");
    },
    get go() {
      return message("next.access.viewer.go");
    },
    get zoomIn() {
      return message("next.access.viewer.zoomIn");
    },
    get zoomOut() {
      return message("next.access.viewer.zoomOut");
    },
    get annotations() {
      return message("next.access.viewer.annotations");
    },
    get back() {
      return message("next.access.viewer.back");
    },
    backTo: (context: string) => message("next.access.viewer.backTo", { context }),
    get backToResult() {
      return message("next.access.viewer.backToResult");
    },
    get view() {
      return message("next.access.viewer.view");
    },
    viewFile: (name: string) => message("next.access.viewer.viewFile", { name }),
    get retry() {
      return message("next.access.viewer.retry");
    },
    get add() {
      return message("next.access.viewer.add");
    },
    get library() {
      return message("next.access.viewer.library");
    },
    get references() {
      return message("next.access.viewer.references");
    },
    remote: {
      get title() {
        return message("viewer.remoteTitle");
      },
      get help() {
        return message("viewer.remoteHelp");
      },
      get chooseConfig() {
        return message("viewer.remoteImport");
      },
      get forget() {
        return message("viewer.remoteForget");
      },
      get notConfigured() {
        return message("viewer.remoteNotConfigured");
      },
      destination: (destination: string) => message("viewer.remoteDestination", { destination }),
      get plaintext() {
        return message("viewer.remotePlaintext");
      },
      get path() {
        return message("viewer.remotePath");
      },
      get index() {
        return message("viewer.remoteIndex");
      },
      get reference() {
        return message("viewer.remoteReference");
      },
      get referenceHelp() {
        return message("viewer.remoteReferenceHelp");
      },
      get locus() {
        return message("viewer.locus");
      },
      get consent() {
        return message("viewer.remoteConsent");
      },
      get open() {
        return message("viewer.remoteOpen");
      },
      get connecting() {
        return message("next.access.viewer.remoteConnecting");
      },
      get connectionChanged() {
        return message("next.access.viewer.remoteConnectionChanged");
      },
      get consentRequired() {
        return message("next.access.viewer.remoteConsentRequired");
      },
      get destinationLabel() {
        return message("next.access.viewer.remoteDestinationLabel");
      },
      get grantExpired() {
        return message("next.access.viewer.remoteGrantExpired");
      },
      notice: (destination: string) => message("next.access.viewer.remoteNotice", { destination }),
      get offline() {
        return message("next.access.viewer.remoteOffline");
      },
      get pathInvalid() {
        return message("next.access.viewer.remotePathInvalid");
      },
      get referenceLabel() {
        return message("next.access.viewer.remoteReference");
      },
      get referenceInvalid() {
        return message("next.access.viewer.remoteReferenceInvalid");
      },
      get networkSettings() {
        return message("next.settings.networkSettings");
      },
    },
    get repair() {
      return message("next.access.viewer.repair");
    },
    get indexTool() {
      return message("next.access.viewer.indexTool");
    },
    get setupTools() {
      return message("next.access.viewer.setupTools");
    },
    problems: {
      get trackMissing() {
        return message("next.access.viewer.problems.trackMissing");
      },
      get trackOnlineOnly() {
        return message("next.access.viewer.problems.trackOnlineOnly");
      },
      get trackChanged() {
        return message("next.access.viewer.problems.trackChanged");
      },
      get trackDenied() {
        return message("next.access.viewer.problems.trackDenied");
      },
      get trackUnavailable() {
        return message("next.access.viewer.problems.trackUnavailable");
      },
      get indexMissing() {
        return message("next.access.viewer.problems.indexMissing");
      },
      get referenceMissing() {
        return message("next.access.viewer.problems.referenceMissing");
      },
      get referenceUnverified() {
        return message("next.access.viewer.problems.referenceUnverified");
      },
      get referenceIndexMissing() {
        return message("next.access.viewer.problems.referenceIndexMissing");
      },
      get referenceCompressedIndexMissing() {
        return message("next.access.viewer.problems.referenceCompressedIndexMissing");
      },
      get unsupportedFile() {
        return message("next.access.viewer.problems.unsupportedFile");
      },
      get headerToolMissing() {
        return message("next.access.viewer.problems.headerToolMissing");
      },
      get libraryUnavailable() {
        return message("next.access.viewer.problems.libraryUnavailable");
      },
      get onlineOnlyTooMany() {
        return message("next.access.viewer.problems.onlineOnlyTooMany");
      },
    },
  },
  phone: {
    get title() {
      return message("next.access.phone.title");
    },
    get intro() {
      return message("next.access.phone.intro");
    },
    get unavailable() {
      return message("next.access.phone.unavailable");
    },
    get explanation() {
      return message("next.access.phone.explanation");
    },
    get safeguards() {
      return message("next.access.phone.safeguards");
    },
    get connection() {
      return message("next.access.phone.connection");
    },
    get approval() {
      return message("next.access.phone.approval");
    },
    get permissions() {
      return message("next.access.phone.permissions");
    },
    get log() {
      return message("next.access.phone.log");
    },
  },
};

export type DesktopAccessPage = keyof typeof accessText;
