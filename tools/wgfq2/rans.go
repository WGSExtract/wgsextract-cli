package main

import "slices"

// Block-static rANS (Duda, arXiv:1311.2540), four contiguous record
// lanes. With S12 and L=2^15 a symbol needs at most one 16-bit refill.
const (
	scale = 12
	slots = 1 << scale
	lower = 1 << 15
	lanes = 4
)

type interval struct{ start, freq uint32 }

func normalise(counts []uint32, table []interval) bool {
	total, largest := 0, 0
	for s, c := range counts {
		total += int(c)
		if c > counts[largest] {
			largest = s
		}
	}
	if total == 0 {
		return false
	}
	sum := 0
	for s, c := range counts {
		if c != 0 {
			v := max(1, int(c)*slots/total)
			table[s].freq = uint32(v)
			sum += v
		}
	}
	for sum > slots {
		largest = 0
		for s, r := range table {
			if r.freq > table[largest].freq {
				largest = s
			}
		}
		take := min(sum-slots, int(table[largest].freq)-1)
		table[largest].freq -= uint32(take)
		sum -= take
	}
	table[largest].freq += uint32(slots - sum)
	var start uint32
	for s, r := range table {
		table[s].start = start
		start += r.freq
	}
	return true
}

func encodeRANS(a alphabet, q []byte, lengths []int) []byte {
	n := len(a.symbols)
	contexts := n * min(n, 16) * 8
	counts := make([]uint32, contexts*n)
	ids := make([]uint16, len(q))
	j := 0
	for _, length := range lengths {
		var h history
		for i := 0; i < length; i++ {
			s := int(a.rank[q[j]])
			id := h.context(i, n)
			ids[j] = uint16(id)
			counts[id*n+s]++
			j++
			h.update(i, s)
		}
	}
	table := make([]interval, len(counts))
	out := a.header()
	mark := len(out)
	out = le.AppendUint32(out, 0)
	used, previous := 0, -1
	for id := 0; id < contexts; id++ {
		row := table[id*n : (id+1)*n]
		if !normalise(counts[id*n:(id+1)*n], row) {
			continue
		}
		out = number(out, id-previous-1)
		previous = id
		used++
		for _, r := range row {
			out = number(out, int(r.freq))
		}
	}
	le.PutUint32(out[mark:], uint32(used))
	start := 0
	for l := 0; l < lanes; l++ {
		end := start
		for _, k := range lengths[l*len(lengths)/lanes : (l+1)*len(lengths)/lanes] {
			end += k
		}
		x := uint32(lower)
		mark = len(out)
		out = append(out, make([]byte, 8)...)
		for j := end - 1; j >= start; j-- {
			r := table[int(ids[j])*n+int(a.rank[q[j]])]
			if x >= ((lower>>scale)<<16)*r.freq {
				out = append(out, byte(x>>8), byte(x))
				x >>= 16
			}
			x = (x/r.freq)<<scale + x%r.freq + r.start
		}
		le.PutUint32(out[mark:], x)
		le.PutUint32(out[mark+4:], uint32(len(out)-mark-8))
		slices.Reverse(out[mark+8:])
		start = end
	}
	return out
}

type lane struct {
	x       uint32
	data    []byte
	out     []byte
	lengths []int
}

func (l *lane) refill(x uint32) bool {
	if x < lower {
		if len(l.data) < 2 {
			return false
		}
		x = x<<16 | uint32(le.Uint16(l.data))
		l.data = l.data[2:]
	}
	l.x = x
	return true
}

type lookup struct {
	packed    []uint32 // four-symbol fixed length path only
	symbols   []byte
	intervals []interval
}

func readTables(src *cursor, n int, fast bool) (lookup, error) {
	var t lookup
	contexts := n * min(n, 16) * 8
	used := src.u32()
	if used < 1 || used > contexts {
		return t, corrupt
	}
	if fast {
		t.packed = make([]uint32, contexts*slots)
	} else {
		t.symbols = make([]byte, contexts*slots)
		t.intervals = make([]interval, contexts*n)
	}
	id := -1
	for u := 0; u < used; u++ {
		id += src.number() + 1
		if src.bad || id >= contexts {
			return t, corrupt
		}
		start := 0
		for s := 0; s < n; s++ {
			f := src.number()
			if src.bad || start+f > slots {
				return t, corrupt
			}
			base := id*slots + start
			if fast {
				// Top byte stores rank+1, so an absent context is detectable.
				for i := 0; i < f; i++ {
					t.packed[base+i] = uint32((s+1)<<24 | (f-1)<<12 | i)
				}
			} else {
				t.intervals[id*n+s] = interval{uint32(start), uint32(f)}
				for i := 0; i < f; i++ {
					t.symbols[base+i] = byte(s)
				}
			}
			start += f
		}
		if start != slots {
			return t, corrupt
		}
	}
	return t, nil
}

func decodeRANS(a alphabet, out []byte, lengths []int, src *cursor) ([]byte, error) {
	n := len(a.symbols)
	fast := n == 4 && len(lengths) > 0
	if fast {
		for _, k := range lengths {
			if k != lengths[0] {
				fast = false
				break
			}
		}
	}
	t, err := readTables(src, n, fast)
	if err != nil {
		return nil, err
	}
	var group [lanes]lane
	offset := 0
	for i := range group {
		l := &group[i]
		l.x = uint32(src.u32())
		size := src.u32()
		l.data = src.take(size)
		if src.bad || l.x < lower || l.x >= 1<<31 || size%2 != 0 {
			return nil, corrupt
		}
		l.lengths = lengths[i*len(lengths)/lanes : (i+1)*len(lengths)/lanes]
		end := offset
		for _, k := range l.lengths {
			end += k
		}
		l.out = out[offset:end]
		offset = end
	}
	if !src.done() {
		return nil, corrupt
	}
	if fast {
		if !decodeFour(&group, t.packed, a.symbols, lengths[0]) {
			return nil, corrupt
		}
	} else {
		for i := range group {
			l := &group[i]
			j := 0
			for _, length := range l.lengths {
				var h history
				for k := 0; k < length; k++ {
					id := h.context(k, n)
					slot := l.x & (slots - 1)
					s := int(t.symbols[id*slots+int(slot)])
					r := t.intervals[id*n+s]
					if r.freq == 0 || !l.refill(r.freq*(l.x>>scale)+slot-r.start) {
						return nil, corrupt
					}
					l.out[j] = a.symbols[s]
					j++
					h.update(k, s)
				}
			}
		}
	}
	for _, l := range group {
		if l.x != lower || len(l.data) != 0 {
			return nil, corrupt
		}
	}
	return out, nil
}

// Advance the four independent states in lockstep. Only the final row can
// be uneven because the writer splits by record count, not by byte offset.
func decodeFour(group *[lanes]lane, table []uint32, symbols []byte, length int) bool {
	for row := 0; row < len(group[lanes-1].lengths); row++ {
		var prev, change [lanes]int
		for k := 0; k < length; k++ {
			pos := position(k) * 2
			for i := range group {
				l := &group[i]
				if row >= len(l.lengths) {
					continue
				}
				id := prev[i]*8 + pos
				if change[i] >= 24 {
					id++
				}
				cell := table[id*slots+int(l.x&(slots-1))]
				if cell == 0 || !l.refill(((cell>>12&4095)+1)*(l.x>>scale)+(cell&4095)) {
					return false
				}
				s := int(cell>>24) - 1
				l.out[row*length+k] = symbols[s]
				last := prev[i] >> 2
				if k != 0 {
					change[i] += max(s-last, last-s)
				}
				prev[i] = s*4 + last
			}
		}
	}
	return true
}
