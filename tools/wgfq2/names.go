package main

import (
	"bytes"
	"strconv"
)

// Reject non-canonical decimals rather than normalising an opaque name.
func decimal(b []byte) (int, bool) {
	if len(b) == 0 || len(b) > 8 || len(b) > 1 && b[0] == '0' {
		return 0, false
	}
	v := 0
	for _, c := range b {
		if c < '0' || c > '9' {
			return 0, false
		}
		v = v*10 + int(c-'0')
	}
	return v, true
}

type nameState struct {
	coord   [3]int
	ordinal int
}

func (s *nameState) encode(cols *[nCols][]byte, name, first []byte) {
	space := bytes.IndexByte(name, ' ')
	if len(first) == len(name) && space >= 0 && space+1 < len(name) && first[space+1] == '1' && name[space+1] == '2' && bytes.Equal(name[:space+1], first[:space+1]) && bytes.Equal(name[space+2:], first[space+2:]) {
		cols[names] = append(cols[names], '=')
		return
	}
	raw := func() { cols[names] = append(append(cols[names], '!'), name...) }
	if space < 0 {
		raw()
		return
	}
	end := space
	dot, ordinal := -1, 0
	if bytes.HasPrefix(name, []byte("@ERR")) {
		dot = bytes.IndexByte(name, '.')
		end = bytes.LastIndexByte(name, '/')
		if dot < 0 || dot >= space || end <= space {
			raw()
			return
		}
		var ok bool
		ordinal, ok = decimal(name[dot+1 : space])
		if !ok {
			raw()
			return
		}
	}
	prefix := name[:end]
	var values [3]int
	for j := 2; j >= 0; j-- {
		k := bytes.LastIndexByte(prefix, ':')
		if k < 0 {
			raw()
			return
		}
		v, ok := decimal(prefix[k+1:])
		if !ok {
			raw()
			return
		}
		values[j] = v
		prefix = prefix[:k]
	}
	if dot >= 0 {
		if len(prefix) <= space {
			raw()
			return
		}
		cols[names] = append(append(cols[names], 'E'), prefix[:dot+1]...)
		cols[names] = delta(cols[names], ordinal-s.ordinal)
		s.ordinal = ordinal
		prefix = prefix[space:]
	} else {
		cols[names] = append(cols[names], 'C')
	}
	cols[names] = append(append(cols[names], prefix...), '\n')
	cols[suffix] = append(cols[suffix], name[end:]...)
	for j, v := range values {
		cols[tile+j] = delta(cols[tile+j], v-s.coord[j])
	}
	s.coord = values
}

func (s *nameState) decode(cols *[nCols]cursor, first []byte, buf []byte) ([]byte, error) {
	src := &cols[names]
	op := src.u8()
	buf = buf[:0]
	switch op {
	case '!':
		return append(buf, src.line()...), nil
	case '=':
		k := bytes.IndexByte(first, ' ')
		if k < 0 || k+1 >= len(first) || first[k+1] != '1' {
			return nil, corrupt
		}
		buf = append(buf, first...)
		buf[k+1] = '2'
		return buf, nil
	case 'E':
		k := bytes.IndexByte(src.b, '.')
		if k < 0 || k >= maxLine || bytes.IndexByte(src.b[:k], '\n') >= 0 {
			return nil, corrupt
		}
		buf = append(buf, src.take(k+1)...)
		s.ordinal += src.delta()
		if s.ordinal < 0 || s.ordinal >= 100000000 {
			return nil, corrupt
		}
		buf = strconv.AppendInt(buf, int64(s.ordinal), 10)
	case 'C':
	default:
		return nil, corrupt
	}
	prefix := src.line()
	if src.bad {
		return nil, corrupt
	}
	buf = append(buf, prefix[:len(prefix)-1]...)
	for j := range s.coord {
		c := &cols[tile+j]
		s.coord[j] += c.delta()
		if c.bad || s.coord[j] < 0 || s.coord[j] >= 100000000 {
			return nil, corrupt
		}
		buf = strconv.AppendInt(append(buf, ':'), int64(s.coord[j]), 10)
	}
	tail := cols[suffix].line()
	if cols[suffix].bad {
		return nil, corrupt
	}
	return append(buf, tail...), nil
}
