package main

import (
	"encoding/binary"
	"errors"
	"math"
	"math/bits"
	"runtime"
	"sync"
	"sync/atomic"
)

// The encoder indexes a bounded group of reads and streams the whole
// reference past that index, so its memory follows the group rather than
// the genome, and it reads the FASTA in order instead of at random. A
// placement depends only on the read and the reference, so neither the
// group size nor the worker count changes the archive.

// A k-mer is a seed on both sides when seedSample top bits of its sampling
// product are zero: one k-mer in eight, about 15 per 151-base read.
const seedSample = 3

// defaultGroup is the FASTQ size, in bytes, placed by one reference pass.
const defaultGroup = 192 << 20

// scanBases is the number of seed starts per chunk of reference work.
const scanBases = 1 << 20

// Limits of the packed seed fields.
const maxGroupReads = 1 << 21
const seedOffsetBits = 10

// placement packs the best ungapped hit of a read so that the smallest
// value wins: mismatches, then one-based position, then the strand bit.
type placement uint64

const unplaced = placement(math.MaxUint64)

func newPlacement(mismatches, position int, reverse bool) placement {
	p := placement(mismatches)<<33 | placement(position)<<1
	if reverse {
		p |= 1
	}
	return p
}

func (p placement) mismatches() int { return int(p >> 33) }
func (p placement) position() int   { return int(uint32(p >> 1)) }
func (p placement) reverse() bool   { return p&1 != 0 }

type readGroup struct {
	batches []*batch
	size    int
	records int
}

func (g *readGroup) add(b *batch) {
	g.batches = append(g.batches, b)
	g.size += b.size
	g.records += len(b.lengths)
}

// full reports whether the largest possible block could overrun the group.
func (g *readGroup) full(limit int) bool {
	return g.size+maxBlock > limit || g.records+2*maxRecords > maxGroupReads
}

func seedable(n int) bool { return n >= seedLength && n <= maxPrediction }

// worthPlacing skips blocks, such as long-read ones, where short reads hold
// under one base in 64 and could not repay a pass over the reference.
func (b *batch) worthPlacing() bool {
	short := 0
	for _, n := range b.lengths {
		if seedable(n) {
			short += n
		}
	}
	return short > 0 && short >= len(b.bases)/64
}

// A seed is a sampled k-mer. Its key is the smaller of its forward and
// reverse-complement codes, so both strands give the same key and only the
// side bit tells them apart. Odd k-mers never equal their own complement.
type seed struct {
	key  uint64
	last uint32 // index of its last base in the text, above the side bit
}

func (s seed) at() int       { return int(s.last>>1) + 1 - seedLength }
func (s seed) reverse() bool { return s.last&1 != 0 }

// A seedScan finds the seeds of a text in blocks. Every base stores a seed
// and only a sampled one advances the count, because a branch taken once in
// eight bases costs more to mispredict than the unused stores.
type seedScan struct {
	forward, backward uint64
	valid             int // bases since the last one outside ACGT
	found             [seedBlock]seed
}

const seedBlock = 1 << 11

func (s *seedScan) each(text []byte, emit func([]seed)) {
	s.valid = 0
	for from := 0; from < len(text); from += seedBlock {
		if found := s.block(text[from:min(from+seedBlock, len(text))], from); len(found) != 0 {
			emit(found)
		}
	}
}

func (s *seedScan) block(text []byte, from int) []seed {
	forward, backward, valid := s.forward, s.backward, s.valid
	n := 0
	for i, c := range text {
		v := uint64(baseRank[c])
		if v >= 4 {
			valid = 0
			continue
		}
		forward = (forward<<2 | v) & seedMask
		backward = backward>>2 | (3-v)<<(2*(seedLength-1))
		valid++
		key := min(forward, backward)
		s.found[n&(seedBlock-1)] = seed{key, uint32(from+i)<<1 | uint32((backward-forward)>>63)}
		sampled := (key*0x9e3779b97f4a7c15>>(64-seedSample) - 1) >> 63
		n += int(sampled & (uint64(seedLength-1-valid) >> 63))
	}
	s.forward, s.backward, s.valid = forward, backward, valid
	return s.found[:n]
}

// readIndex lists the sampled seeds of one group in hash buckets. An entry
// holds 32 hash bits, the read ordinal, the seed offset and its strand.
type readIndex struct {
	reads    [][]byte
	best     []atomic.Uint64
	filter   []uint64
	starts   []uint32
	entries  []uint64
	bucketAt int // shift of a hash that leaves the bucket number
	filterAt int
}

func (x *readIndex) bucket(h uint64) int { return int(h >> x.bucketAt) }

func (x *readIndex) filterBit(h uint64) (int, uint64) {
	k := h >> x.filterAt
	return int(k >> 6), 1 << (k & 63)
}

// readSeeds is the number of seeds a read keeps in the index.
const readSeeds = 6

// A seedPicker keeps up to readSeeds seeds of a read: the least repeated
// ones first and, where only some of equal rank fit, evenly spaced ones.
type seedPicker struct {
	scan               seedScan
	all, equal, picked []seed
}

func (p *seedPicker) pick(read []byte, repeats *repeatSketch) []seed {
	p.all = p.all[:0]
	p.scan.each(read, func(found []seed) { p.all = append(p.all, found...) })
	if len(p.all) <= readSeeds {
		return p.all
	}
	p.picked = p.picked[:0]
	for level := uint8(0); len(p.picked) < readSeeds; level++ {
		p.equal = p.equal[:0]
		for _, f := range p.all {
			if repeats.level(seedHash(f.key)) == level {
				p.equal = append(p.equal, f)
			}
		}
		n := len(p.equal)
		room := min(n, readSeeds-len(p.picked))
		for k := range room {
			p.picked = append(p.picked, p.equal[(2*k+1)*n/(2*room)])
		}
	}
	return p.picked
}

// newReadIndex counts the picked seeds of each bucket, then fills the
// buckets in read order.
func newReadIndex(reads [][]byte, repeats *repeatSketch) *readIndex {
	x := &readIndex{reads: reads, best: make([]atomic.Uint64, len(reads))}
	bucketBits := max(4, bits.Len(uint(len(reads)*readSeeds))-1)
	x.bucketAt = 64 - bucketBits
	x.filterAt = x.bucketAt - 5
	x.starts = make([]uint32, 1<<bucketBits+1)
	x.filter = make([]uint64, 1<<(bucketBits+5-6))
	var p seedPicker
	seeds := 0
	for i, read := range reads {
		x.best[i].Store(uint64(unplaced))
		for _, f := range p.pick(read, repeats) {
			h := seedHash(f.key)
			x.starts[x.bucket(h)+1]++
			word, bit := x.filterBit(h)
			x.filter[word] |= bit
			seeds++
		}
	}
	for b := 1; b < len(x.starts); b++ {
		x.starts[b] += x.starts[b-1]
	}
	x.entries = make([]uint64, seeds)
	// starts[b] walks to the end of bucket b, which is where b+1 starts.
	for i, read := range reads {
		for _, f := range p.pick(read, repeats) {
			h := seedHash(f.key)
			b := x.bucket(h)
			x.entries[x.starts[b]] = h<<32 | uint64(i)<<(seedOffsetBits+1) | uint64(f.at())<<1 | uint64(f.last&1)
			x.starts[b]++
		}
	}
	copy(x.starts[1:], x.starts)
	x.starts[0] = 0
	return x
}

func (x *readIndex) try(e uint64, reverse bool, win []byte, at, origin, low, high int) {
	id := int(uint32(e) >> (seedOffsetBits + 1))
	read := x.reads[id]
	offset := int(e>>1) & (1<<seedOffsetBits - 1)
	flipped := reverse != (e&1 != 0)
	if flipped {
		offset = len(read) - seedLength - offset
	}
	from := at - offset
	if pos := origin + from; pos < low || pos+len(read) > high {
		return
	}
	position := origin + from + 1
	best := placement(x.best[id].Load())
	limit := best.mismatches()
	// Nothing at or after an exact hit can win, and other seeds of a read
	// usually repeat the diagonal that is already the best.
	if limit == 0 && position >= best.position() || position == best.position() && flipped == best.reverse() {
		return
	}
	n := mismatches(read, win[from:from+len(read)], flipped, limit)
	if n > limit {
		return
	}
	p := newPlacement(n, position, flipped)
	for p < best && !x.best[id].CompareAndSwap(uint64(best), uint64(p)) {
		best = placement(x.best[id].Load())
	}
}

const eachByte = 0x0101010101010101

func differentBytes(a, b uint64) int {
	x := a ^ b
	const low = 0x7f * eachByte
	return bits.OnesCount64(((x&low + low) | x) &^ low)
}

// complementBytes complements A, C, G and T in a word of ASCII and keeps N,
// the only one of them with bit 3 set. Other ambiguity codes can change to
// values that miscount a reverse-strand score; stored edits never use it.
func complementBytes(w uint64) uint64 {
	flip := 0x15*eachByte ^ (w>>1&eachByte)*0x11
	return w ^ flip&^((w>>3&eachByte)*0xff)
}

// mismatches counts differences between a read of at least eight bases and
// the reference, stopping after the word that passes limit.
func mismatches(read, ref []byte, flipped bool, limit int) int {
	n := len(read)
	ref = ref[:n]
	count := 0
	k := 0
	if flipped {
		for ; k+8 <= n; k += 8 {
			w := bits.ReverseBytes64(binary.LittleEndian.Uint64(read[n-k-8:]))
			count += differentBytes(complementBytes(w), binary.LittleEndian.Uint64(ref[k:]))
			if count > limit {
				return count
			}
		}
	} else {
		for ; k+8 <= n; k += 8 {
			count += differentBytes(binary.LittleEndian.Uint64(read[k:]), binary.LittleEndian.Uint64(ref[k:]))
			if count > limit {
				return count
			}
		}
	}
	if k == n {
		return count
	}
	// Reload the last word and drop the bytes already counted.
	drop := 8 * (8 - (n - k))
	last := binary.LittleEndian.Uint64(ref[n-8:])
	var w uint64
	if flipped {
		w = complementBytes(bits.ReverseBytes64(binary.LittleEndian.Uint64(read)))
	} else {
		w = binary.LittleEndian.Uint64(read[n-8:])
	}
	return count + differentBytes(w>>drop, last>>drop)
}

// A chunk of seed starts [from, to) in the contig [low, high).
type scanSpan struct{ from, to, low, high int }

func (r *reference) scanSpans() []scanSpan {
	var spans []scanSpan
	low := 0
	for _, high := range r.ends {
		for from := low; from+seedLength <= high; from += scanBases {
			spans = append(spans, scanSpan{from, min(from+scanBases, high-seedLength+1), low, high})
		}
		low = high
	}
	return spans
}

var errScanStopped = errors.New("reference scan stopped")

// eachChunk passes every chunk of the reference, with its margins, to visit
// on GOMAXPROCS workers. win[0] is reference base origin.
func (r *reference) eachChunk(stopped func() bool, visit func(win []byte, s scanSpan, origin int)) error {
	spans := r.scanSpans()
	workers := min(len(spans), max(1, runtime.GOMAXPROCS(0)))
	errs := make([]error, workers)
	var next atomic.Int64
	var failed atomic.Bool
	var wait sync.WaitGroup
	for w := range workers {
		wait.Add(1)
		go func() {
			defer wait.Done()
			var scratch, buf []byte
			for {
				k := int(next.Add(1)) - 1
				if k >= len(spans) || failed.Load() {
					return
				}
				if stopped() {
					errs[w] = errScanStopped
					return
				}
				s := spans[k]
				origin := max(s.low, s.from-maxPrediction)
				n := min(s.high, s.to+maxPrediction) - origin
				if cap(buf) < n {
					buf = make([]byte, scanBases+2*maxPrediction)
				}
				buf = buf[:n]
				if err := readLayout(r.file, r.runs, buf, origin, &scratch); err != nil {
					errs[w] = err
					failed.Store(true)
					return
				}
				visit(buf, s, origin)
			}
		}()
	}
	wait.Wait()
	return errors.Join(errs...)
}

// Reads from satellites and other long repeat families share seeds with
// tens of thousands of positions, so a few percent of the reads would take
// nearly all the scoring time. repeatSketch estimates how many reference
// positions share a seed from one position in repeatSample, counted in
// hashed counters, about three to a slot. A slot keeps k when its seeds should be tried at one
// position in 2^k. That needs only the reference, so the positions a read
// tries do not depend on the other reads.
type repeatSketch struct {
	levels []uint8
	shift  int
}

const repeatSample = 16

// Beyond about repeatLimit positions, a seed tries a pseudorandom subset.
const repeatLimit = 256

func (r *reference) countRepeats(stopped func() bool) error {
	total := r.ends[len(r.ends)-1]
	slotBits := bits.Len(uint(total / (2 << seedSample * repeatSample)))
	sketch := &repeatSketch{shift: 64 - slotBits}
	counts := make([]atomic.Uint32, 1<<slotBits)
	err := r.eachChunk(stopped, func(win []byte, s scanSpan, origin int) {
		var scan seedScan
		first := s.from - origin
		scan.each(win[first:s.to-origin+seedLength-1], func(found []seed) {
			for _, f := range found {
				if seedHash(uint64(s.from+f.at()))%repeatSample == 0 {
					counts[seedHash(f.key)>>sketch.shift].Add(1)
				}
			}
		})
	})
	if err != nil {
		return err
	}
	sketch.levels = make([]uint8, len(counts))
	for i := range counts {
		sketch.levels[i] = uint8(bits.Len32(counts[i].Load() * repeatSample / repeatLimit))
	}
	r.repeats = sketch
	return nil
}

func (c *repeatSketch) level(h uint64) uint8 { return c.levels[h>>c.shift] }

func (x *readIndex) scan(win []byte, s scanSpan, origin int, repeats *repeatSketch) {
	var scan seedScan
	first := s.from - origin
	scan.each(win[first:s.to-origin+seedLength-1], func(found []seed) {
		for _, f := range found {
			h := seedHash(f.key)
			if word, bit := x.filterBit(h); x.filter[word]&bit == 0 {
				continue
			}
			at := first + f.at()
			if thin := repeats.level(h); thin != 0 && seedHash(uint64(origin+at))>>32&(1<<thin-1) != 0 {
				continue
			}
			b := x.bucket(h)
			for _, e := range x.entries[x.starts[b]:x.starts[b+1]] {
				if uint32(e>>32) == uint32(h) {
					x.try(e, f.reverse(), win, at, origin, s.low, s.high)
				}
			}
		}
	})
}

// locate returns the best ungapped placement of every record in the group,
// one slice per batch, or nil for a batch that is not worth placing.
func (r *reference) locate(batches []*batch, stopped func() bool) ([][]placement, error) {
	out := make([][]placement, len(batches))
	var reads [][]byte
	for k, b := range batches {
		if !b.worthPlacing() {
			continue
		}
		out[k] = make([]placement, len(b.lengths))
		at := 0
		for _, n := range b.lengths {
			if seedable(n) {
				reads = append(reads, b.bases[at:at+n])
			}
			at += n
		}
	}
	if len(reads) == 0 {
		return out, nil
	}
	if r.repeats == nil {
		if err := r.countRepeats(stopped); err != nil {
			return nil, err
		}
	}
	x := newReadIndex(reads, r.repeats)
	if len(x.entries) != 0 {
		if err := r.eachChunk(stopped, func(win []byte, s scanSpan, origin int) { x.scan(win, s, origin, r.repeats) }); err != nil {
			return nil, err
		}
	}
	id := 0
	for k, b := range batches {
		if out[k] == nil {
			continue
		}
		for i, n := range b.lengths {
			out[k][i] = unplaced
			if seedable(n) {
				out[k][i] = placement(x.best[id].Load())
				id++
			}
		}
	}
	return out, nil
}
