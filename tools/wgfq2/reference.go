package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"errors"
	"io"
	"os"
	"runtime"
	"runtime/debug"
	"slices"
	"sort"
	"sync"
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
	spans   spanCache
	seeds   []uint64 // encode only
	// Reused (hash, slot value) pairs for one batch of sampled windows.
	pendingSeeds []uint64
	rescueIndex  rescueIndex
	windowBuf    []byte
	reversedRead []byte
}

// fork returns a view of r that shares the opened file, layout and seed
// table, which are read only after the open, but has its own scratch
// buffers, so that blocks can be predicted concurrently.
func (r *reference) fork() *reference {
	if r == nil {
		return nil
	}
	return &reference{file: r.file, id: r.id, ends: r.ends, runs: r.runs, seeds: r.seeds, spans: spanCache{file: r.file}}
}

func openReference(path string, index bool) (*reference, error) {
	if path == "" {
		return nil, nil
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	r := &reference{file: f, spans: spanCache{file: f}}
	if err = r.scan(index); err != nil {
		f.Close()
		return nil, err
	}
	return r, nil
}

// Where one contig name lies in the opened file.
type nameSpan struct {
	offset int64
	length int
}

// One contig's digest job. Its layout runs are a private copy, because the
// scanner keeps appending to the shared list while workers read the file.
type contigSpan struct {
	index, start, end int
	runs              []lineRun
}

// Hash completed contigs on bounded workers while the scanner parses the
// rest. Each worker rereads its contig through the parsed layout, so the
// digest covers exactly the bytes later predictions read.
func (r *reference) hashContigs(jobs <-chan contigSpan, digests chan<- [][32]byte, done chan<- error) {
	workers := max(1, runtime.GOMAXPROCS(0))
	var wait sync.WaitGroup
	var mu sync.Mutex
	var first error
	var sums [][32]byte
	for range workers {
		wait.Add(1)
		go func() {
			defer wait.Done()
			buf := make([]byte, 1<<20)
			var scratch []byte
			for job := range jobs {
				h := sha256.New()
				var err error
				for pos := job.start; pos < job.end && err == nil; pos += len(buf) {
					chunk := buf[:min(len(buf), job.end-pos)]
					if err = readLayout(r.file, job.runs, chunk, pos, &scratch); err == nil {
						h.Write(chunk)
					}
				}
				mu.Lock()
				if err != nil && first == nil {
					first = err
				}
				for len(sums) <= job.index {
					sums = append(sums, [32]byte{})
				}
				h.Sum(sums[job.index][:0])
				mu.Unlock()
			}
		}()
	}
	wait.Wait()
	digests <- sums
	done <- first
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
		paceCollections(len(r.seeds) * 8)
	}
	in := fastaLines{file: r.file, buf: make([]byte, maxLine)}
	// Names can each be nearly maxLine long, so keep only where they are
	// and reread them for the identity, as the workers reread sequences.
	var names []nameSpan
	jobs := make(chan contigSpan, 64)
	digests := make(chan [][32]byte, 1)
	hashed := make(chan error, 1)
	go r.hashContigs(jobs, digests, hashed)
	// The seed index is built in order on its own goroutine, from batches
	// of about 1 MiB of bases, while this one parses the next lines.
	type seedBatch struct {
		bases []byte
		start int
	}
	batches := make(chan seedBatch, 2)
	free := make(chan []byte, 4)
	indexed := make(chan struct{})
	for range cap(free) {
		free <- nil
	}
	go func() {
		for b := range batches {
			r.addSeeds(b.bases, b.start)
			free <- b.bases[:0]
		}
		close(indexed)
	}()
	// Always drain the workers before returning, including on parse errors.
	stop := func(err error) error {
		close(jobs)
		close(batches)
		<-indexed
		return errors.Join(err, <-hashed)
	}
	var offset int64
	start, total, firstRun := 0, 0, 0
	pending := <-free
	invalid := errors.New("invalid or oversized FASTA reference")
	// Retain a partial seed at each seam.
	flush := func(final bool) {
		n := len(pending)
		if !final {
			n = (n - seedLength) / seedStride * seedStride
		}
		next := append(<-free, pending[n:]...)
		batches <- seedBatch{pending, total - len(pending)}
		pending = next
	}
	finish := func() error {
		if total == start {
			return invalid
		}
		if index {
			flush(true)
		}
		jobs <- contigSpan{len(r.ends), start, total, append([]lineRun(nil), r.runs[firstRun:]...)}
		r.ends = append(r.ends, total)
		start = total
		firstRun = len(r.runs)
		return nil
	}
	for {
		raw, e := in.next()
		if e != nil {
			return stop(e)
		}
		if len(raw) == 0 {
			break
		}
		line := bytes.TrimSuffix(raw, []byte("\n"))
		line = bytes.TrimSuffix(line, []byte("\r"))
		if len(line) == 0 {
			return stop(invalid)
		}
		if line[0] == '>' {
			if offset != 0 {
				if err := finish(); err != nil {
					return stop(err)
				}
			}
			name := line[1:]
			if j := bytes.IndexAny(name, " \t"); j >= 0 {
				name = name[:j]
			}
			if len(name) == 0 || len(r.ends) >= 1<<20 {
				return stop(invalid)
			}
			names = append(names, nameSpan{offset + 1, len(name)})
		} else {
			if offset == 0 || total+len(line) > 1<<32-1 {
				return stop(invalid)
			}
			if total == start || r.runs[len(r.runs)-1].width != len(line) || r.runs[len(r.runs)-1].stride != len(raw) {
				if len(r.runs) >= 1<<20 {
					return stop(invalid)
				}
				r.runs = append(r.runs, lineRun{total, len(line), len(raw), offset})
			}
			total += len(line)
			if index {
				pending = append(pending, line...)
				if len(pending) >= 1<<20 {
					flush(false)
				}
			}
			offset += int64(len(raw))
			// Take the following lines of the same layout in one step.
			if a := r.runs[len(r.runs)-1]; raw[len(raw)-1] == '\n' {
				lines := in.sameLayout(a.width, a.stride, (1<<32-1-total)/a.width)
				for k := 0; k < len(lines); k += a.stride {
					total += a.width
					if index {
						pending = append(pending, lines[k:k+a.width]...)
						if len(pending) >= 1<<20 {
							flush(false)
						}
					}
				}
				offset += int64(len(lines))
			}
			continue
		}
		offset += int64(len(raw))
	}
	if err := finish(); err != nil {
		return stop(err)
	}
	if err := stop(nil); err != nil {
		return err
	}
	sums := <-digests
	identity := sha256.New()
	identity.Write([]byte("WGFQ2-FASTA\x01"))
	previous := 0
	var name []byte
	for i, span := range names {
		name = slices.Grow(name[:0], span.length)[:span.length]
		if _, err := r.file.ReadAt(name, span.offset); err != nil {
			return err
		}
		identity.Write(binary.LittleEndian.AppendUint32(nil, uint32(len(name))))
		identity.Write(name)
		identity.Write(binary.LittleEndian.AppendUint32(nil, uint32(r.ends[i]-previous)))
		identity.Write(sums[i][:])
		previous = r.ends[i]
	}
	copy(r.id[:], identity.Sum(nil))
	return nil
}

var errCoordinate = errors.New("reference interval outside contig")

// fastaLines splits a FASTA file into lines in one buffer of maxLine bytes,
// with the line limits of a bufio.Reader of that size: a terminated line
// may fill the buffer, an unterminated last line must be shorter.
type fastaLines struct {
	file   io.Reader
	buf    []byte
	r, w   int
	failed error // read error or io.EOF, after the buffered bytes
}

// next returns the next line including its LF, or an empty line at the end.
func (in *fastaLines) next() ([]byte, error) {
	for {
		if i := bytes.IndexByte(in.buf[in.r:in.w], '\n'); i >= 0 {
			line := in.buf[in.r : in.r+i+1]
			in.r += i + 1
			return line, nil
		}
		if in.failed != nil {
			line := in.buf[in.r:in.w]
			in.r = in.w
			if in.failed != io.EOF {
				return nil, in.failed
			}
			return line, nil
		}
		if in.w-in.r == len(in.buf) {
			return nil, bufio.ErrBufferFull
		}
		in.w = copy(in.buf, in.buf[in.r:in.w])
		in.r = 0
		n, err := in.file.Read(in.buf[in.w:])
		in.w += n
		if err != nil {
			in.failed = err
		}
	}
}

// fastLayoutBytes bounds one sameLayout step, so that a file of lines
// that each break the layout costs linear time.
const fastLayoutBytes = 64 << 10

// sameLayout consumes at most limit whole buffered lines that each have
// width bases and stride bytes and are not headers, exactly as next would
// split them, and returns them. It checks the expected terminator bytes of
// each line, then counts the line feeds once to rule out any other split.
func (in *fastaLines) sameLayout(width, stride, limit int) []byte {
	b := in.buf[in.r:min(in.w, in.r+fastLayoutBytes)]
	n := min(len(b)/stride, limit)
	crlf := stride == width+2
	if stride != width+1 && !crlf {
		return nil
	}
	k := 0
	for ; k < n; k++ {
		line := b[k*stride : (k+1)*stride]
		if line[0] == '>' || line[stride-1] != '\n' || (line[stride-2] == '\r') != crlf {
			break
		}
	}
	b = b[:k*stride]
	if bytes.Count(b, []byte{'\n'}) != k {
		return nil
	}
	in.r += len(b)
	return b
}

// gcHeadroom bounds the garbage allowed on top of the seed table.
const gcHeadroom = 256 << 20

// The seed table stays live for the whole encode, so the default GOGC of
// 100 would let garbage grow to the table's size again before a
// collection. The table holds no pointers, so marking it costs nothing and
// a lower percentage only collects the block buffers more often. Never
// raise the percentage or re-enable a disabled collector.
func paceCollections(tableBytes int) {
	want := max(1, min(100, gcHeadroom*100/max(1, tableBytes)))
	if previous := debug.SetGCPercent(want); previous < want {
		debug.SetGCPercent(previous)
	}
}

// Read only the span needed for one prediction, not a private genome copy.
func (r *reference) copyAt(dst []byte, pos int) error {
	end := pos + len(dst)
	i := sort.SearchInts(r.ends, pos+1)
	if pos < 0 || i == len(r.ends) || end > r.ends[i] {
		return errCoordinate
	}
	return readLayout(&r.spans, r.runs, dst, pos, &r.scratch)
}

// Copy bases [pos, pos+len(dst)) through layout runs that cover them.
func readLayout(file io.ReaderAt, runs []lineRun, dst []byte, pos int, scratch *[]byte) error {
	end := pos + len(dst)
	j := sort.Search(len(runs), func(i int) bool { return runs[i].start > pos }) - 1
	for pos < end {
		a := runs[j]
		stop := end
		if j+1 < len(runs) {
			stop = min(stop, runs[j+1].start)
		}
		row, col := (pos-a.start)/a.width, (pos-a.start)%a.width
		n := stop - pos
		span := n + (col+n-1)/a.width*(a.stride-a.width)
		if cap(*scratch) < span {
			*scratch = make([]byte, max(4096, span))
		}
		b := (*scratch)[:span]
		if _, err := file.ReadAt(b, a.offset+int64(row*a.stride+col)); err != nil {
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

// spanCache serves prediction reads from the two most recent padded file
// spans. A read's candidate window, its mate's window and a rescue window
// around the mate usually lie within a few kilobytes, so this saves a
// pread for many of them. The bytes are the same as a direct read.
type spanCache struct {
	file  *os.File
	spans [2]struct {
		offset int64
		data   []byte
	}
	next int
}

const spanPad = 2 << 10

func (c *spanCache) ReadAt(b []byte, off int64) (int, error) {
	end := off + int64(len(b))
	for _, s := range c.spans {
		if off >= s.offset && end <= s.offset+int64(len(s.data)) {
			return copy(b, s.data[off-s.offset:]), nil
		}
	}
	s := &c.spans[c.next]
	c.next ^= 1
	s.offset = max(0, off-spanPad)
	size := int(end-s.offset) + spanPad
	s.data = slices.Grow(s.data[:0], size)[:size]
	n, err := c.file.ReadAt(s.data, s.offset)
	s.data = s.data[:n]
	if int64(n) < end-s.offset {
		return 0, err
	}
	return copy(b, s.data[off-s.offset:]), nil
}
