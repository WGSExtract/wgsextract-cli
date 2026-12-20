package main

import (
	"bufio"
	"bytes"
	"errors"
	"io"
)

type record [4][]byte

func content(line []byte) []byte {
	if len(line) == 0 || line[len(line)-1] != '\n' {
		return line
	}
	return bytes.TrimSuffix(line[:len(line)-1], []byte{'\r'})
}

func (r record) size() int { return len(r[0]) + len(r[1]) + len(r[2]) + len(r[3]) }

func (r record) valid() bool {
	for i, b := range r {
		if len(b) == 0 || len(b) > maxLine || i != 3 && b[len(b)-1] != '\n' {
			return false
		}
	}
	return r[0][0] == '@' && r[2][0] == '+' && len(content(r[1])) == len(content(r[3]))
}

const whitespace = " \t\r\n\v\f"

func mateID(header []byte, mate byte) []byte {
	name := bytes.TrimLeft(header[1:], whitespace)
	if k := bytes.IndexAny(name, whitespace); k >= 0 {
		tag := bytes.TrimLeft(name[k:], whitespace)
		name = name[:k]
		if len(tag) >= 2 && tag[1] == ':' && (tag[0] == '1' || tag[0] == '2') && tag[0] != mate {
			return nil
		}
	}
	if n := len(name); n >= 2 && name[n-2] == '/' && (name[n-1] == '1' || name[n-1] == '2') {
		if name[n-1] != mate {
			return nil
		}
		name = name[:n-2]
	}
	return name
}

func matches(first, second []byte) bool {
	a := mateID(first, '1')
	return len(a) > 0 && bytes.Equal(a, mateID(second, '2'))
}

// Keep just one look-ahead record per file outside the block.
type reader struct {
	in  *bufio.Reader
	buf []byte
}

var badFastq = errors.New("invalid or oversized four-line FASTQ")

func (f *reader) next() (record, error) {
	var r record
	f.buf = f.buf[:0]
	for i := range r {
		line, err := f.in.ReadSlice('\n')
		if err != nil {
			if err != io.EOF {
				return r, err
			}
			if i == 0 && len(line) == 0 {
				return r, io.EOF
			}
			if i != 3 {
				return r, badFastq
			}
		}
		start := len(f.buf)
		f.buf = append(f.buf, line...)
		r[i] = f.buf[start:]
	}
	if !r.valid() {
		return r, badFastq
	}
	return r, nil
}

type batch struct {
	size                                int
	lengths                             []int
	meta, plus, names, bases, qualities []byte
}

func (b *batch) add(r record) {
	seq, q := content(r[1]), content(r[3])
	ending := byte(len(r[1])-len(seq)-1) | byte(len(r[3])-len(q))<<1
	b.size += r.size()
	b.lengths = append(b.lengths, len(seq))
	b.meta = append(number(b.meta, len(seq)), ending)
	b.plus = append(b.plus, r[2]...)
	b.names = append(b.names, r[0]...)
	b.bases = append(b.bases, seq...)
	b.qualities = append(b.qualities, q...)
}

func readBatches(inputs []io.Reader, emit func(*batch) error) error {
	var files [2]reader
	for m, r := range inputs {
		files[m].in = bufio.NewReaderSize(r, maxLine)
	}
	var b batch
	for {
		first, err := files[0].next()
		if err != nil && err != io.EOF {
			return err
		}
		var second record
		if len(inputs) == 2 {
			var e error
			second, e = files[1].next()
			if e != nil && e != io.EOF {
				return e
			}
			if e != err {
				return errors.New("different FASTQ mate counts")
			}
			if e == nil && !matches(first[0], second[0]) {
				return errors.New("FASTQ mate identifiers disagree")
			}
		}
		if err == io.EOF {
			break
		}
		size := first.size() + second.size()
		if size > maxBlock {
			return badFastq
		}
		if b.size+size > maxBlock || len(b.lengths) == maxRecords*len(inputs) {
			if err := emit(&b); err != nil {
				return err
			}
			b = batch{}
		}
		b.add(first)
		if len(inputs) == 2 {
			b.add(second)
		}
	}
	if b.size != 0 {
		return emit(&b)
	}
	return nil
}
