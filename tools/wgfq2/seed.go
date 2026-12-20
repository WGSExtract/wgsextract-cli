package main

import "slices"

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
