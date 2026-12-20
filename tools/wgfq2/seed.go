package main

import (
	"slices"
	"sort"
)

// One sampled 31-mer per 18 bases. A collision just replaces a hint;
// candidates are always extended and compared to the original bytes.
const seedLength = 31
const seedStride = 18
const maxPrediction = 1024
const seedMask = 1<<(2*seedLength) - 1

var baseRank = func() (rank [256]byte) {
	for i := range rank {
		rank[i] = 4
	}
	for i, b := range []byte("ACGT") {
		rank[b] = byte(i)
	}
	return
}()

func seedHash(key uint64) uint64 {
	return ((key * 0x9e3779b97f4a7c15) ^ (key >> 27)) * 0x9e3779b97f4a7c15
}

// Hash a whole batch before touching the table. A tight loop of independent
// random stores keeps many cache misses in flight; interleaving them with
// the sampling loop measured about twice as slow on the 2 GiB table.
func (r *reference) addSeeds(b []byte, start int) {
	pending := r.pendingSeeds[:0]
	// Roll each sampled window forward by one stride. Bit k of invalid marks
	// a non-ACGT byte k positions back, so the window test is branch free.
	var key, invalid uint64
	const window = 1<<seedLength - 1
	next := 0
	for at := 0; at+seedLength <= len(b); at += seedStride {
		for _, c := range b[next : at+seedLength] {
			v := baseRank[c]
			key = key<<2 | uint64(v&3)
			invalid = invalid<<1 | uint64(v>>2)
		}
		next = at + seedLength
		if invalid&window == 0 {
			h := seedHash(key & seedMask)
			pending = append(pending, h, h&0xffffffff00000000|uint64(start+at+1))
		}
	}
	mask := len(r.seeds) - 1
	for k := 0; k < len(pending); k += 2 {
		r.seeds[int(pending[k])&mask] = pending[k+1]
	}
	r.pendingSeeds = pending
}

func reverseComplement(b []byte) {
	for i, j := 0, len(b)-1; i <= j; i, j = i+1, j-1 {
		b[i], b[j] = complement[b[j]], complement[b[i]]
	}
}

var complement = func() (c [256]byte) {
	for i := range c {
		c[i] = byte(i)
	}
	for i, b := range []byte("ACGT") {
		c[b] = "TGCA"[i]
	}
	return
}()

type prediction struct {
	position int // one based, zero means escape
	reverse  bool
}

// Try both strands without materialising the reverse of every read. The
// residual is always computed in read order, including case and ambiguity.
func (r *reference) predict(seq, dst []byte) (prediction, error) {
	if len(seq) < seedLength || len(seq) > maxPrediction {
		return prediction{}, nil
	}
	var fwd, rev uint64
	valid, attempts := 0, 0
	// Seeds along one read usually repeat a rejected candidate; skip those
	// rather than reading and comparing the same span again.
	var tried [32]int
	for i, c := range seq {
		v := baseRank[c]
		if v >= 4 {
			valid = 0
			continue
		}
		fwd = (fwd<<2 | uint64(v)) & seedMask
		rev = rev>>2 | uint64(3-v)<<(2*(seedLength-1))
		valid++
		if valid < seedLength {
			continue
		}
		for strand, key := range [2]uint64{fwd, rev} {
			h := seedHash(key)
			slot := r.seeds[int(h)&(len(r.seeds)-1)]
			if uint32(h>>32) != uint32(slot>>32) || slot == 0 {
				continue
			}
			offset := i + 1 - seedLength
			if strand == 1 {
				offset = len(seq) - i - 1
			}
			p := int(uint32(slot)) - offset
			if p <= 0 {
				continue
			}
			key := p<<1 | strand
			if slices.Contains(tried[:attempts], key) {
				continue
			}
			if attempts == 32 {
				return prediction{}, nil
			}
			tried[attempts] = key
			attempts++
			if err := r.copyAt(dst, p-1); err == errCoordinate {
				continue
			} else if err != nil {
				return prediction{}, err
			}
			if strand == 1 {
				reverseComplement(dst)
			}
			mismatches := 0
			for k, b := range seq {
				if dst[k] != b {
					mismatches++
				}
			}
			if mismatches <= len(seq)/10 {
				return prediction{p, strand == 1}, nil
			}
		}
	}
	return prediction{}, nil
}

// Mate rescue searches near the predicted mate when seeds missed a read,
// on both strands, so one sampled table miss need not cost an escape. The
// position is cheap next to the mate, so it accepts more substitutions than
// a seed hit: on HG002 pairs, a quarter of the read measured smaller than
// a tenth or a fifth (out/1432/perf2/tune*.log).
const rescueWindow = 1024
const rescueK = 12
const rescueBuckets = 1 << 12

type rescueIndex struct {
	window, reversed []byte
	head             [rescueBuckets]int32
	stamp            [rescueBuckets]uint32
	generation       uint32
	next             []int32
	codes            []uint32
	votes            []int32
	touched          []int32
}

func rescueBucket(code uint32) int { return int(code * 0x9e3779b1 >> 20) }

// Find the best diagonal of seq against the indexed window by 12-mer votes,
// keeping the few most supported diagonals for an exact mismatch count.
func (x *rescueIndex) best(seq []byte) (int, int) {
	n, w := len(seq), len(x.window)
	if cap(x.votes) < n+w {
		x.votes = make([]int32, n+w)
	}
	votes := x.votes[:n+w]
	x.touched = x.touched[:0]
	var code uint32
	valid := 0
	for k, c := range seq {
		v := baseRank[c]
		if v >= 4 {
			valid = 0
			continue
		}
		code = (code<<2 | uint32(v)) & (1<<(2*rescueK) - 1)
		if valid++; valid < rescueK {
			continue
		}
		b := rescueBucket(code)
		if x.stamp[b] != x.generation {
			continue
		}
		for at, chain := x.head[b], 0; at >= 0 && chain < 16; at, chain = x.next[at], chain+1 {
			if x.codes[at] != code {
				continue
			}
			d := int(at) - (k + 1 - rescueK) + n
			if votes[d] == 0 {
				x.touched = append(x.touched, int32(d))
			}
			votes[d]++
		}
	}
	var top [4]int32
	for i := range top {
		top[i] = -1
	}
	for _, d := range x.touched {
		for i := range top {
			if top[i] < 0 || votes[d] > votes[top[i]] {
				copy(top[i+1:], top[i:])
				top[i] = d
				break
			}
		}
	}
	bestDiagonal, bestMismatches := -1, n+1
	for _, d := range top {
		if d < 0 {
			break
		}
		start := int(d) - n
		if start < 0 || start+n > w {
			continue
		}
		mismatches := 0
		for k, b := range seq {
			if x.window[start+k] != b {
				if mismatches++; mismatches >= bestMismatches {
					break
				}
			}
		}
		if mismatches < bestMismatches {
			bestDiagonal, bestMismatches = start, mismatches
		}
	}
	for _, d := range x.touched {
		votes[d] = 0
	}
	return bestDiagonal, bestMismatches
}

// Rescue seq near the one-based position of its predicted mate. The window
// stays inside the mate's contig, so the decoder's interval check holds.
func (r *reference) rescue(seq, dst []byte, anchor int) (prediction, error) {
	n := len(seq)
	if n < 2*rescueK || n > maxPrediction || anchor <= 0 {
		return prediction{}, nil
	}
	pos := anchor - 1
	contig := sort.SearchInts(r.ends, pos+1)
	if contig == len(r.ends) {
		return prediction{}, nil
	}
	low := 0
	if contig > 0 {
		low = r.ends[contig-1]
	}
	from, to := max(low, pos-rescueWindow), min(r.ends[contig], pos+rescueWindow+n)
	if to-from < n {
		return prediction{}, nil
	}
	x := &r.rescueIndex
	x.window = slices.Grow(x.window[:0], to-from)[:to-from]
	if err := r.copyAt(x.window, from); err != nil {
		return prediction{}, err
	}
	x.generation++
	x.next = slices.Grow(x.next[:0], len(x.window))[:len(x.window)]
	x.codes = slices.Grow(x.codes[:0], len(x.window))[:len(x.window)]
	var code uint32
	valid := 0
	for k, c := range x.window {
		v := baseRank[c]
		x.next[k] = -1
		if v >= 4 {
			valid = 0
			continue
		}
		code = (code<<2 | uint32(v)) & (1<<(2*rescueK) - 1)
		if valid++; valid < rescueK {
			continue
		}
		at := k + 1 - rescueK
		x.codes[at] = code
		b := rescueBucket(code)
		if x.stamp[b] != x.generation {
			x.stamp[b] = x.generation
			x.head[b] = -1
		}
		x.next[at] = x.head[b]
		x.head[b] = int32(at)
	}
	forward, forwardMismatches := x.best(seq)
	x.reversed = append(x.reversed[:0], seq...)
	reverseComplement(x.reversed)
	backward, backwardMismatches := x.best(x.reversed)
	start, mismatches, reverse := forward, forwardMismatches, false
	if backwardMismatches < forwardMismatches {
		start, mismatches, reverse = backward, backwardMismatches, true
	}
	if start < 0 || mismatches > n/4 {
		return prediction{}, nil
	}
	copy(dst, x.window[start:start+n])
	if reverse {
		reverseComplement(dst)
	}
	return prediction{from + start + 1, reverse}, nil
}
