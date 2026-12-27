package main

import (
	"bytes"
	"io"
)

// Stored columns never exceed their expanded sizes. Bound the allocation
// before reading the payload, even on a truncated frame with a bogus size.
const maxEncodedBlock = 9 + nCols*14 + 2*maxBlock

const (
	tokenNames  = 1
	mappedBases = 2
)

type block struct {
	opts byte
	cols [nCols]column
}

// Every block has the same column directory. Compare actual stored lengths
// (including residuals) because none of these choices can save a header.
func (b *block) choose(z *compressor, raw *[nCols][]byte, ids []int, option int) {
	candidate := *b
	gain := 0
	for _, id := range ids {
		if id == bases {
			candidate.cols[id] = z.baseColumn(raw[id])
		} else {
			candidate.cols[id] = z.compress(id, raw[id])
		}
		gain += len(b.cols[id].data) - len(candidate.cols[id].data)
	}
	if gain > 0 {
		candidate.opts |= byte(option)
		*b = candidate
	}
}

// encodeBlock takes one placement per record from locate, or none to store
// every sequence without predictions.
func (z *compressor) encodeBlock(batch *batch, mates int, ref *reference, placed []placement) ([]byte, error) {
	var b block
	b.cols[meta] = z.compress(meta, batch.meta)
	b.cols[plus] = z.compress(plus, batch.plus)
	b.cols[qualities] = z.qualityColumn(batch.qualities, batch.lengths)
	b.cols[names] = z.compress(names, batch.names)
	b.cols[bases] = z.baseColumn(batch.bases)
	var raw [nCols][]byte
	var ns nameState
	var loc location
	var first []byte
	var guesses [2][maxPrediction]byte
	var seqs, guess [2][]byte
	var predicted [2]prediction
	var spare [maxPrediction]byte
	headers := cursor{b: batch.names}
	offset := 0
	for i, length := range batch.lengths {
		second := i%mates == 1
		if !second {
			first = nil
		}
		name := headers.line()
		ns.encode(&raw, name, first)
		first = name
		if placed == nil {
			continue
		}
		// Predict both mates before encoding either, so a missed mate can
		// be rescued near the other one.
		if !second {
			at := offset
			for m := range mates {
				n := batch.lengths[i+m]
				seqs[m] = batch.bases[at : at+n]
				guess[m] = guesses[m][:min(n, maxPrediction)]
				at += n
				var err error
				if predicted[m], err = ref.predict(seqs[m], guess[m], placed[i+m]); err != nil {
					return nil, err
				}
			}
			for m := range mates {
				other := 1 - m
				if mates == 2 && predicted[m].position == 0 && predicted[other].position != 0 {
					var err error
					if predicted[m], err = ref.rescue(seqs[m], guess[m], predicted[other].position); err != nil {
						return nil, err
					}
				}
			}
			// A distant mate is often a repeat copy; prefer a placement next
			// to the other mate when it has no more substitutions. Try the
			// second mate first, since it then costs a relative offset.
			for _, m := range [2]int{1, 0} {
				if mates != 2 || predicted[0].position == 0 || predicted[1].position == 0 || abs(predicted[1].position-predicted[0].position) <= rescueWindow {
					break
				}
				alternative := spare[:len(guess[m])]
				p, err := ref.rescue(seqs[m], alternative, predicted[1-m].position)
				if err != nil {
					return nil, err
				}
				if p.position != 0 && p.cost(seqs[m], alternative) <= predicted[m].cost(seqs[m], guess[m]) {
					predicted[m] = p
					copy(guess[m], alternative)
				}
			}
		}
		offset += length
		m := i % mates
		loc.encode(&raw, seqs[m], guess[m], predicted[m], second)
	}
	b.choose(z, &raw, []int{names, suffix, tile, xCoord, yCoord}, tokenNames)
	if placed != nil {
		b.choose(z, &raw, []int{bases, flags, absolute, relative, events, gaps, edits, shifts}, mappedBases)
	}
	count := uint32(len(batch.lengths))
	payload := le.AppendUint32(nil, count/uint32(mates))
	payload = le.AppendUint32(payload, uint32(batch.size))
	payload = append(payload, b.opts)
	for id, c := range b.cols {
		payload = append(payload, byte(id), c.mode)
		payload = le.AppendUint32(payload, count)
		payload = le.AppendUint32(payload, uint32(c.size))
		payload = le.AppendUint32(payload, uint32(len(c.data)))
		payload = append(payload, c.data...)
	}
	return payload, nil
}

func parseBlock(payload []byte, mates int, ref *reference, columns int) (block, int, int, error) {
	var b block
	src := cursor{b: payload}
	records, size := src.u32(), src.u32()
	b.opts = src.u8()
	if records == 0 || records > maxRecords || size == 0 || size > maxBlock || b.opts > 3 || b.opts&mappedBases != 0 && ref == nil {
		return b, 0, 0, corrupt
	}
	count := records * mates
	total := 0
	for id := range b.cols[:columns] {
		if src.u8() != byte(id) {
			return b, 0, 0, corrupt
		}
		mode := src.u8()
		if src.u32() != count {
			return b, 0, 0, corrupt
		}
		n, stored := src.u32(), src.u32()
		total += n
		if src.bad || n > maxBlock || total > 2*maxBlock || stored > n {
			return b, 0, 0, corrupt
		}
		b.cols[id] = column{mode, n, src.take(stored)}
	}
	if !src.done() {
		return b, 0, 0, corrupt
	}
	return b, count, size, nil
}

type restoration struct {
	cols    [nCols]cursor
	lengths []int
	endings []byte
	opts    byte
	size    int
}

func (r *restoration) expand(payload []byte, mates int, ref *reference, columns int) error {
	b, n, size, err := parseBlock(payload, mates, ref, columns)
	if err != nil {
		return err
	}
	r.opts = b.opts
	r.size = size
	r.lengths = make([]int, n)
	r.endings = make([]byte, n)
	for id, c := range b.cols[:columns] {
		data, err := c.decode(id, r.lengths)
		if err != nil {
			return err
		}
		r.cols[id].b = data
		if id == meta {
			src := &r.cols[meta]
			total := 0
			for i := range r.lengths {
				length := src.number()
				ending := src.u8()
				total += length
				if src.bad || length >= maxLine || ending > 5 || ending < 2 && i < n-mates || total*2 > size {
					return corrupt
				}
				r.lengths[i] = length
				r.endings[i] = ending
			}
			if !src.done() || total != b.cols[qualities].size {
				return corrupt
			}
		}
	}
	return nil
}

var terminators = [3][]byte{nil, {'\n'}, {'\r', '\n'}}

// A missing quality terminator closes that mate permanently. The caller
// must reject a following block, even if all checksums would otherwise pass.
func (r *restoration) write(outputs []io.Writer, ref *reference) (bool, error) {
	var ns nameState
	var loc location
	var namesBuf [2][]byte
	var first, guess []byte
	closed := false
	for i, length := range r.lengths {
		mate := i % len(outputs)
		if mate == 0 {
			first = nil
		}
		var name []byte
		if r.opts&tokenNames != 0 {
			var err error
			name, err = ns.decode(&r.cols, first, namesBuf[mate])
			if err != nil {
				return false, err
			}
			namesBuf[mate] = name[:0]
		} else {
			name = r.cols[names].line()
		}
		if len(name) == 0 || name[0] != '@' || len(name) > maxLine || mate == 1 && !matches(first, name) {
			return false, corrupt
		}
		first = name
		sep := r.cols[plus].line()
		if len(sep) == 0 || sep[0] != '+' {
			return false, corrupt
		}
		var seq []byte
		if r.opts&mappedBases != 0 {
			if cap(guess) < length {
				guess = make([]byte, length)
			}
			seq = guess[:length]
			if err := loc.decode(&r.cols, ref, seq, mate == 1); err != nil {
				return false, err
			}
		} else {
			seq = r.cols[bases].take(length)
		}
		q := r.cols[qualities].take(length)
		ending := r.endings[i]
		se, qe := terminators[1+(ending&1)], terminators[ending>>1]
		if len(qe) == 0 {
			closed = true
		}
		if !validBody(seq, se, length) || !validBody(q, qe, length) {
			return false, corrupt
		}
		r.size -= len(name) + len(sep) + 2*length + len(se) + len(qe)
		if r.size < 0 {
			return false, corrupt
		}
		for _, b := range [][]byte{name, seq, se, sep, q, qe} {
			if _, err := outputs[mate].Write(b); err != nil {
				return false, err
			}
		}
	}
	if r.size != 0 {
		return false, corrupt
	}
	for _, c := range r.cols {
		if !c.done() {
			return false, corrupt
		}
	}
	return closed, nil
}

func validBody(b, term []byte, length int) bool {
	return len(b) == length && length+len(term) > 0 && length+len(term) <= maxLine && bytes.IndexByte(b, '\n') < 0 && !(len(term) == 1 && length > 0 && b[length-1] == '\r')
}

func abs(n int) int { return max(n, -n) }

func differences(a, b []byte) int {
	n := 0
	for k := range a {
		if a[k] != b[k] {
			n++
		}
	}
	return n
}
