export const MAX_LOG_CHARS = 256 * 1024;
export const LOG_POLL_BASE_MS = 1_200;
export const LOG_POLL_MAX_MS = 8_000;

export interface LogSnapshot {
  text: string;
  truncated: boolean;
  offset?: number;
  generation?: string;
  unchanged?: boolean;
  fullUrl?: string;
}

export function clampLogText(text: string, truncated: boolean): { text: string; truncated: boolean } {
  const excess = text.length - MAX_LOG_CHARS;
  if (excess <= 0) return { text, truncated };
  const first = text.charCodeAt(excess);
  const trimmed = text.slice(excess + (first >= 0xdc00 && first <= 0xdfff ? 1 : 0));
  return { text: trimmed, truncated: true };
}

export function appendLogChunk(
  existing: string,
  delta: string,
  alreadyTruncated: boolean
): { text: string; truncated: boolean } {
  if (!delta) return { text: existing, truncated: alreadyTruncated };
  return clampLogText(existing + delta, alreadyTruncated);
}

export function parseContentRangeTotal(header: string | null): number | undefined {
  if (!header) return undefined;
  const match = /^bytes\s+(?:\*|\d+-\d+)\/(\d+)$/i.exec(header.trim());
  if (!match) return undefined;
  const total = Number(match[1]);
  return Number.isSafeInteger(total) && total >= 0 ? total : undefined;
}

export function parseLogOffset(response: Response): number | undefined {
  const raw = response.headers.get("x-wgse-log-offset");
  if (raw && /^\d+$/.test(raw.trim())) {
    const parsed = Number(raw.trim());
    if (Number.isSafeInteger(parsed) && parsed >= 0) return parsed;
  }
  return parseContentRangeTotal(response.headers.get("content-range"));
}

export function parseLogGeneration(response: Response): string | undefined {
  const raw = response.headers.get("x-wgse-log-generation")?.trim();
  return raw || undefined;
}

const LOG_GENERATION_V2_RE = /^v2:([0-9a-f]{32}):(\d+):([0-9a-f]{32}):(\d+):([0-9a-f]{32})$/;
const LOG_GENERATION_ANCHOR_BYTES = 256;

interface ParsedLogGenerationV2 {
  fileId: string;
  prefixLen: number;
  prefixHash: string;
  deliveredEnd: number;
  tailHash: string;
}

function parseLogGenerationV2(raw: string): ParsedLogGenerationV2 | undefined {
  const match = LOG_GENERATION_V2_RE.exec(raw);
  if (!match) return undefined;
  const [, fileId, rawPrefixLen, prefixHash, rawDeliveredEnd, tailHash] = match;
  if (!fileId || !rawPrefixLen || !prefixHash || !rawDeliveredEnd || !tailHash) return undefined;
  const prefixLen = Number(rawPrefixLen);
  const deliveredEnd = Number(rawDeliveredEnd);
  if (
    !Number.isSafeInteger(prefixLen) ||
    !Number.isSafeInteger(deliveredEnd) ||
    prefixLen < 0 ||
    prefixLen > LOG_GENERATION_ANCHOR_BYTES ||
    deliveredEnd < 0 ||
    prefixLen !== Math.min(LOG_GENERATION_ANCHOR_BYTES, deliveredEnd)
  ) {
    return undefined;
  }
  return {
    fileId,
    prefixLen,
    prefixHash,
    deliveredEnd,
    tailHash,
  };
}

export function isCompatibleAppendGeneration(
  previous: string | undefined,
  next: string | undefined,
  previousOffset?: number,
  nextOffset?: number
): boolean {
  if (previous === undefined || next === undefined) return true;
  const prevParsed = parseLogGenerationV2(previous);
  const nextParsed = parseLogGenerationV2(next);
  if (!prevParsed || !nextParsed) {
    return previous === next;
  }
  if (previousOffset !== undefined && prevParsed.deliveredEnd !== previousOffset) return false;
  if (nextOffset !== undefined && nextParsed.deliveredEnd !== nextOffset) return false;
  if (prevParsed.fileId !== nextParsed.fileId) return false;
  if (nextParsed.deliveredEnd < prevParsed.deliveredEnd) return false;
  if (nextParsed.prefixLen < prevParsed.prefixLen) return false;
  if (nextParsed.prefixLen === prevParsed.prefixLen && nextParsed.prefixHash !== prevParsed.prefixHash) {
    return false;
  }
  if (nextParsed.deliveredEnd === prevParsed.deliveredEnd && nextParsed.tailHash !== prevParsed.tailHash) {
    return false;
  }
  return true;
}

export function nextLogPollDelayMs(unchangedCount: number, baseMs = LOG_POLL_BASE_MS, maxMs = LOG_POLL_MAX_MS): number {
  if (unchangedCount <= 0) return baseMs;
  return Math.min(maxMs, baseMs * 2 ** Math.min(unchangedCount, 4));
}

export async function readLogSnapshot(
  response: Response
): Promise<{ text: string; truncated: boolean; offset?: number; generation?: string }> {
  const reader = response.body?.pipeThrough(new TextDecoderStream()).getReader();
  let text = "";
  let truncated = response.headers.get("x-wgse-log-truncated") === "1";
  try {
    while (reader) {
      const { value, done } = await reader.read();
      if (done) break;
      text += value;
      const clamped = clampLogText(text, truncated);
      text = clamped.text;
      truncated = clamped.truncated;
    }
  } finally {
    reader?.releaseLock();
  }
  const offset = parseLogOffset(response);
  const generation = parseLogGeneration(response);
  return {
    text,
    truncated,
    ...(offset !== undefined ? { offset } : {}),
    ...(generation !== undefined ? { generation } : {}),
  };
}
