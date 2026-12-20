package main

import "encoding/binary"

// Carry-less range coding (Martin, 1979; Subbotin, 1999). The encoder
// and decoder share every interval update, including unsigned wraparound.
func rangeQuality(a alphabet, q []byte, lengths []int, src *cursor) ([]byte, error) {
	n := len(a.symbols)
	contexts := n * min(n, 48) * 32
	freq := make([]uint16, contexts*n)
	totals := make([]uint32, contexts)
	var low, code uint32
	width := ^uint32(0)
	out := a.header()
	if src != nil {
		b := src.take(4)
		if src.bad {
			return nil, corrupt
		}
		code = binary.BigEndian.Uint32(b)
	}
	j := 0
	for _, length := range lengths {
		var h history
		for i := 0; i < length; i++ {
			id := h.adaptiveContext(i, n)
			f := freq[id*n : (id+1)*n]
			total := totals[id]
			if total == 0 {
				for k := range f {
					f[k] = 1
				}
				total = uint32(n)
			}
			width /= total
			var cum uint32
			s := 0
			if src == nil {
				s = int(a.rank[q[j]])
				for _, v := range f[:s] {
					cum += uint32(v)
				}
			} else {
				target := (code - low) / width
				if target >= total {
					return nil, corrupt
				}
				for cum+uint32(f[s]) <= target {
					cum += uint32(f[s])
					s++
				}
				q[j] = a.symbols[s]
			}
			low += cum * width
			width *= uint32(f[s])
			for {
				if low^(low+width) >= 1<<24 {
					if width >= 1<<16 {
						break
					}
					width = -low & 65535
				}
				if src == nil {
					out = append(out, byte(low>>24))
				} else {
					code = code<<8 | uint32(src.u8())
					if src.bad {
						return nil, corrupt
					}
				}
				low <<= 8
				width <<= 8
			}
			f[s] += 16
			total += 16
			if total > 65536-256 {
				total = 0
				for k, v := range f {
					f[k] = (v + 1) / 2
					total += uint32(f[k])
				}
			}
			totals[id] = total
			h.update(i, s)
			j++
		}
	}
	if src == nil {
		return binary.BigEndian.AppendUint32(out, low), nil
	}
	if !src.done() || code != low {
		return nil, corrupt
	}
	return q, nil
}
