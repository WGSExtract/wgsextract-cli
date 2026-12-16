"""Structured VCF header attributes, including quoted commas and escapes."""

from __future__ import annotations


def attributes(body: str) -> dict[str, str]:
    """Single-pass O(N) parser for structured VCF header key=value attributes.

    Preserves quoted strings (including commas and backslash escapes inside
    quotes) without regex backtracking on malformed or unclosed quotes.
    """
    result: dict[str, str] = {}
    n = len(body)
    i = 0
    while i < n:
        while i < n and (body[i] == "," or body[i].isspace()):
            i += 1
        if i >= n:
            break
        key_start = i
        while i < n and body[i] not in "=, \t\r\n":
            i += 1
        key = body[key_start:i]
        if i >= n or body[i] != "=":
            while i < n and body[i] != ",":
                i += 1
            continue
        i += 1  # consume '='
        val_start = i
        if i < n and body[i] == '"':
            i += 1
            while i < n:
                ch = body[i]
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    i += 1
                    break
                i += 1
            val = body[val_start:i]
            while i < n and body[i] != ",":
                i += 1
        else:
            while i < n and body[i] != ",":
                i += 1
            val = body[val_start:i]
        if key:
            result[key] = val
    return result
