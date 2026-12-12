package runner

import "unicode/utf8"

// TailBuffer keeps the last limit bytes written to it in amortized O(len(chunk)) time,
// matching gui/app/web/src/server/tail-buffer.ts.
type TailBuffer struct {
	limit   int
	chunks  [][]byte
	head    int
	size    int
	dropped bool
}

// NewTailBuffer constructs a TailBuffer retaining at most limit bytes.
func NewTailBuffer(limit int) *TailBuffer {
	if limit < 0 {
		limit = 0
	}
	return &TailBuffer{limit: limit}
}

// Truncated reports whether any leading bytes were dropped due to the byte limit.
func (b *TailBuffer) Truncated() bool {
	return b.dropped
}

// Len returns the number of currently retained bytes.
func (b *TailBuffer) Len() int {
	return b.size
}

// Write appends p (copying it so callers may reuse p) and trims from the head if needed.
func (b *TailBuffer) Write(p []byte) (int, error) {
	n := len(p)
	if n == 0 {
		return 0, nil
	}
	if b.limit == 0 {
		b.dropped = true
		return n, nil
	}
	if n >= b.limit {
		cp := make([]byte, b.limit)
		copy(cp, p[n-b.limit:])
		b.chunks = [][]byte{cp}
		b.head = 0
		if n > b.limit || b.size > 0 {
			b.dropped = true
		}
		b.size = b.limit
		return n, nil
	}

	cp := make([]byte, n)
	copy(cp, p)
	b.chunks = append(b.chunks, cp)
	b.size += n

	for b.size > b.limit && b.head < len(b.chunks) {
		first := b.chunks[b.head]
		excess := b.size - b.limit
		if len(first) <= excess {
			b.chunks[b.head] = nil
			b.head++
			b.size -= len(first)
		} else {
			b.chunks[b.head] = first[excess:]
			b.size -= excess
		}
		b.dropped = true
	}

	if b.head > 64 && b.head*2 > len(b.chunks) {
		compacted := make([][]byte, len(b.chunks)-b.head)
		copy(compacted, b.chunks[b.head:])
		b.chunks = compacted
		b.head = 0
	}
	return n, nil
}

// Bytes returns the retained bytes concatenated together.
func (b *TailBuffer) Bytes() []byte {
	if b.size == 0 {
		return nil
	}
	out := make([]byte, 0, b.size)
	for _, c := range b.chunks[b.head:] {
		out = append(out, c...)
	}
	return out
}

// Text returns the retained bytes as UTF-8, skipping up to 3 leading continuation bytes
// when truncation cut through the middle of a multi-byte UTF-8 sequence.
func (b *TailBuffer) Text() string {
	raw := b.Bytes()
	if len(raw) == 0 {
		return ""
	}
	start := 0
	if b.dropped {
		maxSkip := 3
		if len(raw) < maxSkip {
			maxSkip = len(raw)
		}
		for start < maxSkip && !utf8.RuneStart(raw[start]) {
			start++
		}
	}
	return string(raw[start:])
}
