package main

import "bytes"

const maxAlphabet = 96

type alphabet struct {
	symbols []byte
	rank    [256]byte
}

func makeAlphabet(q []byte) alphabet {
	var a alphabet
	for _, s := range q {
		a.rank[s] = 1
	}
	for b, seen := range a.rank {
		if seen != 0 {
			a.rank[b] = byte(len(a.symbols))
			a.symbols = append(a.symbols, byte(b))
		}
	}
	return a
}

func (a alphabet) header() []byte { return append([]byte{byte(len(a.symbols))}, a.symbols...) }

func (z *compressor) qualityColumn(q []byte, lengths []int) column {
	c := z.compress(qualities, q)
	a := makeAlphabet(q)
	n := len(a.symbols)
	if n >= 2 && n <= maxAlphabet {
		c.try(rans, encodeRANS(a, q, lengths))
		// Keep four-level blocks on the fast decoder; for wider models charge
		// both candidates' complete tables and lane headers before choosing.
		if n > 4 {
			b, _ := rangeQuality(a, q, lengths, nil)
			c.try(adaptive, b)
		}
	}
	return c
}

func decodeQuality(c column, lengths []int) ([]byte, error) {
	total := 0
	for _, k := range lengths {
		total += k
	}
	if total != c.size {
		return nil, corrupt
	}
	s := cursor{b: c.data}
	n := int(s.u8())
	symbols := s.take(n)
	if s.bad || n < 2 || n > maxAlphabet || !bytes.Equal(makeAlphabet(symbols).symbols, symbols) {
		return nil, corrupt
	}
	a := alphabet{symbols: symbols}
	out := make([]byte, c.size)
	if c.mode == rans {
		return decodeRANS(a, out, lengths, &s)
	}
	return rangeQuality(a, out, lengths, &s)
}

// Previous two ranks, position bucket, and cumulative absolute rank change
// (Bonfield & Mahoney, 2013). History resets at each read, not at N bases.
type history struct{ last, second, change int }

func position(i int) int {
	switch {
	case i < 8:
		return 0
	case i < 32:
		return 1
	case i < 96:
		return 2
	default:
		return 3
	}
}

func (h *history) update(i, s int) {
	if i != 0 {
		h.change += max(h.last-s, s-h.last)
	}
	h.second = h.last
	h.last = s
}

func (h history) context(i, n int) int {
	bins := min(n, 16)
	second := h.second
	if n > 16 {
		second = second * 16 / n
	}
	ctx := ((h.last*bins+second)*4 + position(i)) * 2
	if h.change >= 24 {
		ctx++
	}
	return ctx
}

func (h history) adaptiveContext(i, n int) int {
	bins := min(n, 48)
	d := h.change
	bucket := 0
	switch {
	case d >= 400:
		bucket = 7
	case d >= 160:
		bucket = 6
	case d >= 64:
		bucket = 5
	case d >= 24:
		bucket = 4
	case d >= 10:
		bucket = 3
	case d >= 4:
		bucket = 2
	case d > 0:
		bucket = 1
	}
	return ((h.last*bins+min(h.second, bins-1))*4+position(i))*8 + bucket
}
