package main

import (
	"slices"
	"sort"
)

const seedLength = 31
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
	at       int // gapped only: guess index of the reference shift
	shift    int // zero for an ungapped prediction
}

// cost compares predictions of one read in substitution units.
func (p prediction) cost(seq, guess []byte) int {
	n := differences(seq, guess)
	if p.shift != 0 {
		n += shiftCost
	}
	return n
}

// A shift event costs about as much as two substitutions in the stored
// columns. The encoder looks for one shift of up to shiftRadius bases.
const shiftCost = 2
const shiftRadius = 16

// window reads the reference around [pos, pos+n) with up to margin extra
// bases each side, clamped to the contig that holds the whole interval.
// It returns the bases and the index of pos in them.
func (r *reference) window(pos, n, margin int) ([]byte, int, error) {
	contig := sort.SearchInts(r.ends, pos+1)
	if pos < 0 || contig == len(r.ends) || pos+n > r.ends[contig] {
		return nil, 0, errCoordinate
	}
	low := 0
	if contig > 0 {
		low = r.ends[contig-1]
	}
	from, to := max(low, pos-margin), min(r.ends[contig], pos+n+margin)
	r.windowBuf = slices.Grow(r.windowBuf[:0], to-from)[:to-from]
	if err := readLayout(&r.spans, r.runs, r.windowBuf, from, &r.scratch); err != nil {
		return nil, 0, err
	}
	return r.windowBuf, pos - from, nil
}

// predict turns the best ungapped placement of seq into a prediction and
// fills dst with its guess. One reference shift may replace substitutions.
// The residual is always computed in read order, including case and
// ambiguity.
func (r *reference) predict(seq, dst []byte, best placement) (prediction, error) {
	if best == unplaced {
		return prediction{}, nil
	}
	n := len(seq)
	limit := n / 4
	win, base, err := r.window(best.position()-1, n, shiftRadius)
	if err != nil {
		return prediction{}, err
	}
	read := seq
	if best.reverse() {
		r.reversedRead = append(r.reversedRead[:0], seq...)
		reverseComplement(r.reversedRead)
		read = r.reversedRead
	}
	found := prediction{position: best.position(), reverse: best.reverse()}
	cost := differences(read, win[base:base+n])
	if cost > shiftCost {
		if fit := fitShift(read, win, base); fit.mismatches+shiftCost < cost {
			found = fit.prediction(found.position-base, found.reverse)
			shiftedCopy(dst, win[fit.start:], fit.events())
			cost = fit.mismatches + shiftCost
		}
	}
	if cost > limit {
		return prediction{}, nil
	}
	if found.shift == 0 {
		copy(dst, win[base:base+n])
	}
	if found.reverse {
		reverseComplement(dst)
	}
	return found, nil
}

type shiftFit struct {
	start, at, shift, mismatches int
}

func (f shiftFit) events() []shiftEvent { return []shiftEvent{{f.at, f.shift}} }

// prediction converts a fit in a window whose index 0 is one-based origin.
func (f shiftFit) prediction(origin int, reverse bool) prediction {
	return prediction{origin + f.start, reverse, f.at, f.shift}
}

// fitShift finds the fewest mismatches of read (reference orientation) with
// one shift of up to shiftRadius, where the prefix or the suffix stays on
// the diagonal at base. Both diagonals must lie inside win. A shifted
// diagonal is scored only when an exact anchor at the matching read end
// lies on it, which skips most of the work for reads without an indel.
// Ties keep the smaller shift, then positive before negative, then the
// earlier position.
func fitShift(read, win []byte, base int) shiftFit {
	n := len(read)
	best := shiftFit{mismatches: n + 1}
	if base < 0 || base+n > len(win) || n < 2*shiftAnchor {
		return best
	}
	var onBase, onOther [maxPrediction + 1]int16
	prefixMismatches(read, win[base:], onBase[:n+1])
	for size := 1; size <= shiftRadius; size++ {
		for _, s := range [2]int{size, -size} {
			d := base + s
			if d < 0 || d+n > len(win) {
				continue
			}
			other := win[d : d+n]
			suffix := anchored(read, other, n-shiftAnchor) || anchored(read, other, n-2*shiftAnchor)
			prefix := anchored(read, other, 0) || anchored(read, other, shiftAnchor)
			if !suffix && !prefix {
				continue
			}
			prefixMismatches(read, other, onOther[:n+1])
			// Prefix on base, suffix on d: shift s at k, needs k+s >= 0.
			for k := max(1, -s); suffix && k < n; k++ {
				if m := int(onBase[k] + onOther[n] - onOther[k]); m < best.mismatches {
					best = shiftFit{base, k, s, m}
				}
			}
			// Prefix on d, suffix on base: shift -s at k, needs k-s >= 0.
			for k := max(1, s); prefix && k < n; k++ {
				if m := int(onOther[k] + onBase[n] - onBase[k]); m < best.mismatches {
					best = shiftFit{d, k, -s, m}
				}
			}
		}
	}
	return best
}

// Exact bases at one read end that propose a shifted diagonal.
const shiftAnchor = 10

func anchored(read, ref []byte, from int) bool {
	return string(read[from:from+shiftAnchor]) == string(ref[from:from+shiftAnchor])
}

// prefixMismatches sets counts[k] to the mismatches in read[:k] against ref.
func prefixMismatches(read, ref []byte, counts []int16) {
	counts[0] = 0
	var m int16
	for k, b := range read {
		if ref[k] != b {
			m++
		}
		counts[k+1] = m
	}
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

// Index the 12-mers of x.window. A bucket is live only when its stamp
// equals the current generation, so the generation must never repeat while
// a stale stamp could still match: on wrap, clear every stamp.
func (x *rescueIndex) build() {
	if x.generation++; x.generation == 0 {
		clear(x.stamp[:])
		x.generation = 1
	}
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
}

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
	x.build()
	forward, forwardMismatches := x.best(seq)
	x.reversed = append(x.reversed[:0], seq...)
	reverseComplement(x.reversed)
	backward, backwardMismatches := x.best(x.reversed)
	start, mismatches, reverse := forward, forwardMismatches, false
	if backwardMismatches < forwardMismatches {
		start, mismatches, reverse = backward, backwardMismatches, true
	}
	if start < 0 {
		return prediction{}, nil
	}
	if mismatches > shiftCost {
		read := seq
		if reverse {
			read = x.reversed
		}
		if fit := fitShift(read, x.window, start); fit.mismatches+shiftCost < mismatches {
			if fit.mismatches+shiftCost > n/4 {
				return prediction{}, nil
			}
			shiftedCopy(dst, x.window[fit.start:], fit.events())
			if reverse {
				reverseComplement(dst)
			}
			return fit.prediction(from+1, reverse), nil
		}
	}
	if mismatches > n/4 {
		return prediction{}, nil
	}
	copy(dst, x.window[start:start+n])
	if reverse {
		reverseComplement(dst)
	}
	return prediction{position: from + start + 1, reverse: reverse}, nil
}
