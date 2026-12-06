import type { DownloadConsent } from "../jobs/consent.ts";
import { bytes } from "../jobs/format.ts";
import { jobsText } from "../jobs/text.ts";
import { referenceText } from "../references/strings.ts";
import { batchText as t } from "./strings.ts";

export function downloadDisclosure(transfers: DownloadConsent[]) {
  const size = transfers.reduce((sum, { downloadBytes }) => sum + (downloadBytes ?? 0), 0);
  const unknown = transfers.filter(({ downloadBytes }) => downloadBytes == null).length;
  const total = unknown ? (size ? t.total(bytes(size), t.unknownSizeCount(unknown)) : t.sizeUnknown) : bytes(size);
  return [
    t.download(
      transfers
        .map(
          ({ files, origins, folders }) =>
            `${t.downloadPart(files.join(", "), origins.join(", "))} → ${folders.join(", ")}`
        )
        .join("; ")
    ),
    `${referenceText.transferSize}: ${total}.`,
    referenceText.transferCost,
    ...(transfers.some(({ mode }) => mode === "low") ? [jobsText.downloadLow] : []),
  ].join(" ");
}
