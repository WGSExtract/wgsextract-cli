package main

// A relative coordinate predicts from the first mate when available,
// otherwise from the most recent hit. Zero is reserved for escapes.
type location struct {
	previous, first int
	span            []byte // decode only: reference bases under a gapped read
	moves           [maxShiftEvents]shiftEvent
}

// A gapped prediction moves its reference cursor by shift bases from guess
// index at onward, in reference orientation: positive skips reference bases
// (a deletion in the read), negative repeats them (an insertion).
type shiftEvent struct{ at, shift int }

// Decoder bounds for one gapped read; the encoder searches a smaller radius.
const maxShiftEvents = 4
const maxShiftLength = 64

// shiftedSpan returns how many reference bases from the prediction start a
// guess of n bases reads through events, or -1 if a cursor precedes it.
func shiftedSpan(n int, events []shiftEvent) int {
	moved, end := 0, 0
	for _, e := range events {
		end = max(end, e.at+moved)
		moved += e.shift
		if e.at+moved < 0 {
			return -1
		}
	}
	return max(end, n+moved)
}

// shiftedCopy fills dst in reference orientation from span through events.
func shiftedCopy(dst, span []byte, events []shiftEvent) {
	from, moved := 0, 0
	for _, e := range events {
		copy(dst[from:e.at], span[from+moved:])
		from = e.at
		moved += e.shift
	}
	copy(dst[from:], span[from+moved:])
}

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
	if p.shift != 0 {
		op += 4
		cols[shifts] = number(cols[shifts], 1)
		cols[shifts] = number(cols[shifts], p.at-1)
		cols[shifts] = delta(cols[shifts], p.shift)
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
	if cols[flags].bad || op > 8 {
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
	// Version 2 has no shift column, so its empty cursor rejects ops 5-8.
	moves := s.moves[:0]
	if op > 4 {
		op -= 4
		count := cols[shifts].number()
		if count < 1 || count > maxShiftEvents {
			return corrupt
		}
		at := 0
		for range count {
			at += cols[shifts].number() + 1
			shift := cols[shifts].delta()
			if cols[shifts].bad || at >= len(seq) || shift == 0 || abs(shift) > maxShiftLength {
				return corrupt
			}
			moves = append(moves, shiftEvent{at, shift})
		}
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
	if len(moves) == 0 {
		if err := ref.copyAt(seq, p-1); err != nil {
			return err
		}
	} else {
		n := shiftedSpan(len(seq), moves)
		if n < 0 {
			return corrupt
		}
		if cap(s.span) < n {
			s.span = make([]byte, n)
		}
		if err := ref.copyAt(s.span[:n], p-1); err != nil {
			return err
		}
		shiftedCopy(seq, s.span, moves)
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
