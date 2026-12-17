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
