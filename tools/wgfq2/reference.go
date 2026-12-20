package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"errors"
	"io"
	"os"
	"sort"
)

const maxLine = 8 << 20

// Only the concatenated base ordinal goes on disk. Runs describe the line
// layout of this particular open FASTA, including changes in wrap width.
type lineRun struct {
	start, width, stride int
	offset               int64
}

type reference struct {
	file    *os.File
	id      [32]byte
	ends    []int
	runs    []lineRun
	scratch []byte
	seeds   []uint64 // encode only
	// Reused (hash, slot value) pairs for one batch of sampled windows.
	pendingSeeds []uint64
}

func openReference(path string, index bool) (*reference, error) {
	if path == "" {
		return nil, nil
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	r := &reference{file: f}
	if err = r.scan(index); err != nil {
		f.Close()
		return nil, err
	}
	return r, nil
}

func (r *reference) scan(index bool) error {
	info, err := r.file.Stat()
	if err != nil {
		return err
	}
	if index {
		n := 1024
		for n < 1<<28 && int64(n*4) < info.Size() {
			n *= 2
		}
		r.seeds = make([]uint64, n)
	}
	in := bufio.NewReaderSize(r.file, maxLine)
	identity, seq := sha256.New(), sha256.New()
	identity.Write([]byte("WGFQ2-FASTA\x01"))
	var offset int64
	start, total := 0, 0
	var pending []byte
	invalid := errors.New("invalid or oversized FASTA reference")
	// Batch hashing and index construction; retain a partial seed at each seam.
	flush := func(final bool) {
		n := len(pending)
		if !final {
			n = (n - seedLength) / seedStride * seedStride
		}
		seq.Write(pending[:n])
		if index {
			r.addSeeds(pending, total-len(pending))
		}
		pending = append(pending[:0], pending[n:]...)
	}
	finish := func() error {
		if total == start {
			return invalid
		}
		flush(true)
		identity.Write(binary.LittleEndian.AppendUint32(nil, uint32(total-start)))
		identity.Write(seq.Sum(nil))
		seq.Reset()
		r.ends = append(r.ends, total)
		start = total
		return nil
	}
	for {
		raw, e := in.ReadSlice('\n')
		if e != nil && e != io.EOF {
			return e
		}
		if len(raw) == 0 {
			break
		}
		line := bytes.TrimSuffix(raw, []byte("\n"))
		line = bytes.TrimSuffix(line, []byte("\r"))
		if len(line) == 0 {
			return invalid
		}
		if line[0] == '>' {
			if offset != 0 {
				if err := finish(); err != nil {
					return err
				}
			}
			name := line[1:]
			if j := bytes.IndexAny(name, " \t"); j >= 0 {
				name = name[:j]
			}
			if len(name) == 0 || len(r.ends) >= 1<<20 {
				return invalid
			}
			identity.Write(binary.LittleEndian.AppendUint32(nil, uint32(len(name))))
			identity.Write(name)
		} else {
			if offset == 0 || total+len(line) > 1<<32-1 {
				return invalid
			}
			if total == start || r.runs[len(r.runs)-1].width != len(line) || r.runs[len(r.runs)-1].stride != len(raw) {
				if len(r.runs) >= 1<<20 {
					return invalid
				}
				r.runs = append(r.runs, lineRun{total, len(line), len(raw), offset})
			}
			total += len(line)
			pending = append(pending, line...)
			if len(pending) >= 1<<20 {
				flush(false)
			}
		}
		offset += int64(len(raw))
	}
	if err := finish(); err != nil {
		return err
	}
	copy(r.id[:], identity.Sum(nil))
	return nil
}

var errCoordinate = errors.New("reference interval outside contig")

// Read only the span needed for one prediction, not a private genome copy.
func (r *reference) copyAt(dst []byte, pos int) error {
	end := pos + len(dst)
	i := sort.SearchInts(r.ends, pos+1)
	if pos < 0 || i == len(r.ends) || end > r.ends[i] {
		return errCoordinate
	}
	j := sort.Search(len(r.runs), func(i int) bool { return r.runs[i].start > pos }) - 1
	for pos < end {
		a := r.runs[j]
		stop := end
		if j+1 < len(r.runs) {
			stop = min(stop, r.runs[j+1].start)
		}
		row, col := (pos-a.start)/a.width, (pos-a.start)%a.width
		n := stop - pos
		span := n + (col+n-1)/a.width*(a.stride-a.width)
		if cap(r.scratch) < span {
			r.scratch = make([]byte, max(4096, span))
		}
		b := r.scratch[:span]
		if _, err := r.file.ReadAt(b, a.offset+int64(row*a.stride+col)); err != nil {
			return err
		}
		for {
			k := min(n, a.width-col)
			copy(dst, b[:k])
			dst = dst[k:]
			n -= k
			if n == 0 {
				break
			}
			b = b[k+a.stride-a.width:]
			col = 0
		}
		pos = stop
		j++
	}
	return nil
}
