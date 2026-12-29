import { conversionRequiredCode, destructiveDisabledCode, labFileProtectedCode } from "../../../app/shared/policy.ts";
import { message } from "../locale.ts";
import type { ConversionId } from "./convert.ts";
import { moveOp, type FollowUpOp } from "./verification.ts";

export const verificationText = {
  get keep() {
    return message("next.verify.keep");
  },
  ineligible: {
    get sort() {
      return message("next.verify.ineligible.bam-sort");
    },
    get fastq() {
      return message("next.verify.ineligible.bam-unalign");
    },
    get ubam() {
      return message("next.verify.ineligible.bam-to-ubam");
    },
    get subset() {
      return message("next.verify.ineligible.extract-bam-subset");
    },
  } as Partial<Record<ConversionId, string>>,
  get heading() {
    return message("next.verify.heading");
  },
  get verify() {
    return message("next.verify.verify");
  },
  get retry() {
    return message("next.verify.retry");
  },
  get verified() {
    return message("next.verify.verified");
  },
  get checking() {
    return message("next.verify.checking");
  },
  get unavailable() {
    return message("next.verify.unavailable");
  },
  get permissionError() {
    return message("next.verify.permissionError");
  },
  get move() {
    return message("next.verify.move");
  },
  get optIn() {
    return message("next.verify.optIn");
  },
  get moveUnavailable() {
    return message("next.verify.moveUnavailable");
  },
  get confirmation() {
    return message("next.verify.confirmation");
  },
  get suffix() {
    return message("next.verify.suffix");
  },
  get restore() {
    return message("next.verify.restore");
  },
  get noReceipt() {
    return message("next.verify.noReceipt");
  },
  get noMoveReceipt() {
    return message("next.verify.noMoveReceipt");
  },
  get notMoved() {
    return message("next.verify.notMoved");
  },
  get staleMove() {
    return message("next.verify.staleMove");
  },
  get unknownMove() {
    return message("next.verify.unknownMove");
  },
  get unknownVerification() {
    return message("next.verify.unknownVerification");
  },
  get failedWithRecovery() {
    return message("next.verify.failedWithRecovery");
  },
  get moved() {
    return message("next.verify.moved");
  },
  stages: {
    get verify_header() {
      return message("next.verify.stages.verify_header");
    },
    get verify_records() {
      return message("next.verify.stages.verify_records");
    },
    get verify_index() {
      return message("next.verify.stages.verify_index");
    },
    get check_receipt() {
      return message("next.verify.stages.check_receipt");
    },
    get commit_removal() {
      return message("next.verify.stages.commit_removal");
    },
    get source_moved() {
      return message("next.verify.stages.source_moved");
    },
  } as Record<string, string>,
};

export function followUpError(op: FollowUpOp, code?: string) {
  switch (code) {
    case conversionRequiredCode():
      return message("next.verify.errors.this-conversion-receipt-is-no-longer-available-run");
    case "verification_required":
      return message("next.verify.errors.this-verification-receipt-is-no-longer-current-verify");
    case destructiveDisabledCode():
      return verificationText.optIn;
    case labFileProtectedCode():
      return message("next.libraryMeta.deleteOutputsLabBlocked");
    case "busy":
      return message("next.verify.errors.the-server-could-not-check-job-activity-and");
    case "in_use":
    case "workspace_busy":
      return message("next.verify.errors.another-job-is-using-the-server-wait-for");
    case "workspace_changed":
      return message("next.verify.errors.workspaceChanged");
    case "conversion_changed":
      return op === moveOp
        ? verificationText.staleMove
        : message("next.verify.errors.a-file-changed-after-conversion-make-a-new");
    case "index_mismatch":
      return op === moveOp
        ? verificationText.staleMove
        : message("next.verify.errors.the-output-index-did-not-match-a-newly");
    case "reference_mismatch":
      return message("next.verify.errors.the-reference-md-s-could-not-be-matched");
    case "conversion_mismatch":
      return message("next.verify.errors.the-alignment-files-did-not-pass-the-comparison");
    case "path_not_allowed":
      return message("next.verify.errors.a-file-is-outside-the-folders-this-server");
    case "stopping":
      return message("next.verify.errors.the-server-is-stopping-a-new-session-will");
    case "job_server_restarting":
      return message("next.verify.errors.wgs-extract-is-applying-your-folder-changes");
    case "job_server_unavailable":
      return message("next.verify.errors.the-desktop-job-server-was-unavailable-and-did");
    case "unknown_op":
    case "not_found":
      return verificationText.unavailable;
    default:
      return op === moveOp
        ? verificationText.noMoveReceipt
        : message("next.verify.errors.verification-did-not-finish-keep-the-original");
  }
}
