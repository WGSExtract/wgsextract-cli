"""Read PowerShell array arguments for the retired-command guard."""

import re


def extract_ps_array_tokens(text: str, open_paren_index: int) -> list[str]:
    """Extract top-level elements of a PowerShell ``@(...)`` array literal."""
    depth = 1
    i = open_paren_index + 1
    n = len(text)
    tokens: list[str] = []
    while i < n and depth > 0:
        ch = text[i]
        if ch in ("'", '"'):
            quote = ch
            j = i + 1
            while j < n:
                if quote == '"' and text[j] == "`" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == quote:
                    if quote == "'" and j + 1 < n and text[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            if depth == 1:
                tokens.append(text[i + 1 : j])
            i = j + 1
            continue
        if ch == "(":
            if depth == 1:
                tokens.append("<expr>")
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth -= 1
            i += 1
            continue
        if depth == 1 and ch == "$":
            m = re.match(r"\$[A-Za-z0-9_]+", text[i:])
            if m:
                tokens.append(m.group(0))
                i += len(m.group(0))
                continue
        i += 1
    return tokens
