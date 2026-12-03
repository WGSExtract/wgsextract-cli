import type { Conversion } from "./convert.ts";
import { moveOp, type FollowUpOp } from "./verification.ts";

export const verificationText = {
  keep: "Keep it",
  keepBoth: "You’ll have both files. After conversion you can check the new file against the original. Every alignment record is checked, and nothing moves until you say so.",
  ineligible: {
    "bam/sort": "Sorting rewrites the BAM. Only a verified whole BAM ↔ CRAM conversion can replace its original.",
    "bam/unalign": "FASTQ doesn’t keep alignments or read groups, so it can’t replace the original.",
    "bam/to-ubam": "Unaligned BAM doesn’t keep alignments, so it can’t replace the original.",
    "extract/bam-subset": "A subset leaves reads out by design, so it can’t replace the original.",
  } as Partial<Record<Conversion, string>>,
  heading: "Check the new file",
  verify: "Verify conversion",
  retry: "Verify again",
  verified: "The files passed verification.",
  checking: "Checking whether this server can run verification…",
  unavailable: "Verification isn’t available in this preview or on this server.",
  permissionError: "Couldn’t check with the server. Try again.",
  move: "Move original to the recoverable folder",
  optIn: "Moving the original is disabled. If you run your own job server, start it with wgsextract serve --allow-destructive to allow moves. This app doesn’t enable it for you. A new server session needs a new conversion and verification.",
  moveUnavailable: "This preview or server hasn’t made the move available. The original won’t be moved from here.",
  confirmation: "Only the original alignment moves. Its indexes and the converted file stay where they are. This is not the system Trash and does not free disk space.",
  suffix: "The server chooses the folder suffix (*) when you confirm. The folder is hidden on some systems.",
  restore: "To restore the original, move the file from the recovery folder back to the original path. Don’t overwrite an existing file.",
  noReceipt: "The server did not return verification that can authorize a move.",
  noMoveReceipt: "The server did not return a usable recovery location. Check the original folder and the job log before doing anything else.",
  notMoved: "The server did not move the original. Check the original path and the job log.",
  staleMove: "These files no longer match the verification. Keep the original and make a new conversion before trying again.",
  unknownMove: "Couldn’t confirm the outcome of the move. Check the job and look for the original or its recovery folder before doing anything else. Don’t submit another move.",
  unknownVerification: "Couldn’t refresh verification. Check the job status again.",
  failedWithRecovery: "The server reported a problem during the move. The file is preserved at the recovery path below. The original path may also have been restored; check both before restoring it yourself.",
  moved: "The original was moved. The converted file stays where it is.",
  stages: {
    verify_header: "Checking alignment headers and the local reference…",
    verify_records: "Comparing every alignment record…",
    verify_index: "Checking the converted alignment index…",
    check_receipt: "Rechecking all verified files…",
    commit_removal: "Moving the original…",
    source_moved: "Checking the moved file…",
  } as Record<string, string>,
};

export function followUpError(op: FollowUpOp, code?: string) {
  switch (code) {
    case "conversion_required": return "This conversion receipt is no longer available. Run a new conversion on this server before verifying.";
    case "verification_required": return "This verification receipt is no longer current. Verify the conversion again. If the server restarted, you’ll need a new conversion first.";
    case "destructive": return verificationText.optIn;
    case "busy": return "The server could not check job activity and did not start the request. Try again when the server is available.";
    case "in_use":
    case "workspace_busy": return "Another job is using the server. Wait for all jobs to finish before trying again.";
    case "conversion_changed": return op === moveOp ? verificationText.staleMove : "A file changed after conversion. Make a new conversion before verifying.";
    case "index_mismatch": return op === moveOp ? verificationText.staleMove : "The output index did not match a newly built index. Keep the original.";
    case "reference_mismatch": return "The reference MD5s could not be matched to the local FASTA. Keep the original.";
    case "conversion_mismatch": return "The alignment files did not pass the comparison. Keep the original.";
    case "path_not_allowed": return "A file is outside the folders this server is allowed to use.";
    case "stopping": return "The server is stopping. A new session will need a new conversion and verification.";
    case "job_server_unavailable": return "The desktop job server was unavailable and did not receive the request. Try again when it’s available.";
    case "unknown_op":
    case "not_found": return verificationText.unavailable;
    default: return op === moveOp ? verificationText.noMoveReceipt : "Verification did not finish. Keep the original.";
  }
}
