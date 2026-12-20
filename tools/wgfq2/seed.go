package main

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

func (r *reference) addSeeds(b []byte, start int) {
	for i := 0; i+seedLength <= len(b); i += seedStride {
		var key uint64
		var invalid byte
		for _, c := range b[i : i+seedLength] {
			v := baseRank[c]
			invalid |= v
			key = key<<2 | uint64(v)
		}
		if invalid >= 4 {
			continue
		}
		h := seedHash(key)
		r.seeds[int(h)&(len(r.seeds)-1)] = h&0xffffffff00000000 | uint64(start+i+1)
	}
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
			if attempts == 32 {
				return prediction{}, nil
			}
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
