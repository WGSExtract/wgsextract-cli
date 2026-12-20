package main

// A relative coordinate predicts from the first mate when available,
// otherwise from the most recent hit. Zero is reserved for escapes.
type location struct{ previous, first int }

func (s *location) anchor(second bool) int {
	if second && s.first != 0 {
		return s.first
	}
	return s.previous
}

func (s *location) update(p int, second bool) {
	if !second {
		s.first = p
	}
	if p != 0 {
		s.previous = p
	}
}

func (s *location) encode(cols *[nCols][]byte, seq, guess []byte, p prediction, second bool) {
	anchor := s.anchor(second)
	s.update(p.position, second)
	if p.position == 0 {
		cols[flags] = append(cols[flags], 0)
		cols[bases] = append(cols[bases], seq...)
		return
	}
	op := byte(1)
	if p.reverse {
		op++
	}
	if d := p.position - anchor; anchor != 0 && d >= -1<<20 && d < 1<<20 {
		op += 2
		cols[relative] = delta(cols[relative], d)
	} else {
		cols[absolute] = le.AppendUint32(cols[absolute], uint32(p.position))
	}
	cols[flags] = append(cols[flags], op)
	count, last := 0, -1
	for k, b := range seq {
		if b != guess[k] {
			cols[gaps] = number(cols[gaps], k-last-1)
			cols[edits] = append(cols[edits], b)
			last = k
			count++
		}
	}
	cols[events] = number(cols[events], count)
}

func (s *location) decode(cols *[nCols]cursor, ref *reference, seq []byte, second bool) error {
	op := cols[flags].u8()
	if cols[flags].bad || op > 4 {
		return corrupt
	}
	if op == 0 {
		s.update(0, second)
		copy(seq, cols[bases].take(len(seq)))
		if cols[bases].bad {
			return corrupt
		}
		return nil
	}
	if len(seq) == 0 || len(seq) > maxPrediction {
		return corrupt
	}
	var p int
	if op >= 3 {
		anchor := s.anchor(second)
		if anchor == 0 {
			return corrupt
		}
		p = anchor + cols[relative].delta()
	} else {
		p = cols[absolute].u32()
	}
	if p <= 0 || cols[relative].bad || cols[absolute].bad {
		return corrupt
	}
	s.update(p, second)
	if err := ref.copyAt(seq, p-1); err != nil {
		return err
	}
	if op%2 == 0 {
		reverseComplement(seq)
	}
	count := cols[events].number()
	if cols[events].bad || count > len(seq) {
		return corrupt
	}
	pos := -1
	for range count {
		pos += cols[gaps].number() + 1
		if cols[gaps].bad || pos >= len(seq) {
			return corrupt
		}
		seq[pos] = cols[edits].u8()
		if cols[edits].bad {
			return corrupt
		}
	}
	return nil
}
