package main

import (
	"bytes"
	"compress/flate"
	"encoding/binary"
	"errors"
	"io"
)

const (
	maxRecords = 250000
	maxBlock   = 24 << 20
	maxPayload = 128 << 20
)

var corrupt = errors.New("invalid experimental archive")
var le = binary.LittleEndian

type cursor struct {
	b   []byte
	bad bool
}

func (c *cursor) take(n int) []byte {
	if n < 0 || n > len(c.b) {
		c.bad = true
		return nil
	}
	v := c.b[:n]
	c.b = c.b[n:]
	return v
}

func (c *cursor) u8() byte {
	if len(c.b) == 0 {
		c.bad = true
		return 0
	}
	v := c.b[0]
	c.b = c.b[1:]
	return v
}

func (c *cursor) u32() int {
	b := c.take(4)
	if b == nil {
		return 0
	}
	return int(le.Uint32(b))
}

func (c *cursor) number() int {
	v, n := binary.Uvarint(c.b)
	if n <= 0 || v > 1<<32-1 {
		c.bad = true
		return 0
	}
	c.b = c.b[n:]
	return int(v)
}

func (c *cursor) delta() int {
	v := c.number()
	return (v >> 1) ^ -(v & 1)
}

func (c *cursor) line() []byte {
	i := bytes.IndexByte(c.b, '\n')
	if i < 0 || i >= maxLine {
		c.bad = true
		return nil
	}
	return c.take(i + 1)
}

func (c *cursor) done() bool { return !c.bad && len(c.b) == 0 }

func number(b []byte, n int) []byte { return binary.AppendUvarint(b, uint64(n)) }

func delta(b []byte, n int) []byte { return number(b, (n<<1)^(n>>63)) }

const (
	meta = iota
	plus
	names
	suffix
	tile
	xCoord
	yCoord
	bases
	flags
	absolute
	relative
	events
	gaps
	edits
	qualities
	shifts
	nCols
)

// Version 2 archives have no shift column; their directories end at qualities.
const v2Cols = shifts
const (
	literal = iota
	deflated
	packed
	packedDeflated
	rans
	adaptive
)

type column struct {
	mode byte
	size int // bytes after reversing the transform
	data []byte
}

func (c *column) try(mode byte, b []byte) {
	if b != nil && len(b) < len(c.data) {
		c.mode = mode
		c.data = b
	}
}

// Reuse the compressor across independent columns, never its history.
type compressor struct{ w *flate.Writer }

func (z *compressor) deflate(b []byte) []byte {
	if len(b) < 16 {
		return nil
	}
	var buf bytes.Buffer
	if z.w == nil {
		z.w, _ = flate.NewWriter(&buf, flate.BestSpeed)
	} else {
		z.w.Reset(&buf)
	}
	z.w.Write(b)
	z.w.Close()
	return buf.Bytes()
}

func (z *compressor) compress(b []byte) column {
	c := column{literal, len(b), b}
	c.try(deflated, z.deflate(b))
	return c
}

func inflate(b []byte, n int) ([]byte, error) {
	src := bytes.NewReader(b)
	r := flate.NewReader(src)
	defer r.Close()
	dst := make([]byte, n)
	if _, err := io.ReadFull(r, dst); err != nil {
		return nil, corrupt
	}
	if k, err := r.Read(make([]byte, 1)); k != 0 || err != io.EOF || src.Len() != 0 {
		return nil, corrupt
	}
	return dst, nil
}

// Four bases per byte, followed by (distance, literal) exceptions. Stop
// building a losing candidate before its uncompressed size exceeds the input.
func pack(b []byte) []byte {
	p := make([]byte, (len(b)+3)/4)
	prev := -1
	for i, v := range b {
		s := baseRank[v]
		if s == 4 {
			p = append(number(p, i-prev-1), v)
			prev = i
			if len(p) > len(b) {
				return nil
			}
		} else {
			p[i/4] |= s << ((i % 4) * 2)
		}
	}
	return p
}

func unpack(b []byte, n int) ([]byte, error) {
	c := cursor{b: b}
	p := c.take((n + 3) / 4)
	if c.bad {
		return nil, corrupt
	}
	dst := make([]byte, n)
	for i := range dst {
		dst[i] = "ACGT"[(p[i/4]>>((i%4)*2))&3]
	}
	for i := 0; len(c.b) > 0; i++ {
		i += c.number()
		if c.bad || i >= n {
			return nil, corrupt
		}
		dst[i] = c.u8()
		if c.bad {
			return nil, corrupt
		}
	}
	return dst, nil
}

func (z *compressor) baseColumn(b []byte) column {
	c := z.compress(b)
	p := pack(b)
	c.try(packed, p)
	if d := z.deflate(p); d != nil && len(d)+4 < len(c.data) {
		c.try(packedDeflated, append(le.AppendUint32(nil, uint32(len(p))), d...))
	}
	return c
}

func (c column) decode(id int, lengths []int) ([]byte, error) {
	switch c.mode {
	case literal:
		if len(c.data) == c.size {
			return c.data, nil
		}
	case deflated:
		return inflate(c.data, c.size)
	case packed, packedDeflated:
		if id != bases {
			return nil, corrupt
		}
		b := c.data
		if c.mode == packedDeflated {
			src := cursor{b: b}
			n := src.u32()
			if src.bad || n > c.size {
				return nil, corrupt
			}
			var err error
			b, err = inflate(src.b, n)
			if err != nil {
				return nil, err
			}
		}
		return unpack(b, c.size)
	case rans, adaptive:
		if id == qualities {
			return decodeQuality(c, lengths)
		}
	}
	return nil, corrupt
}
