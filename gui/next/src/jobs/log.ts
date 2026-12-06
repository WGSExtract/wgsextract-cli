const MAX_LOG_CHARS = 256 * 1024;

export async function readLogSnapshot(response: Response) {
  const reader = response.body?.pipeThrough(new TextDecoderStream()).getReader();
  let text = "";
  let truncated = response.headers.get("x-wgse-log-truncated") === "1";
  try {
    while (reader) {
      const { value, done } = await reader.read();
      if (done) break;
      text += value;
      const excess = text.length - MAX_LOG_CHARS;
      if (excess > 0) {
        const first = text.charCodeAt(excess);
        text = text.slice(excess + (first >= 0xdc00 && first <= 0xdfff ? 1 : 0));
        truncated = true;
      }
    }
  } finally {
    reader?.releaseLock();
  }
  return { text, truncated };
}
