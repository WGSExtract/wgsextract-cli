package main

import (
	"bytes"
	"math/rand/v2"
	"testing"
)

func TestQualityCoders(t *testing.T) {
	rng := rand.New(rand.NewPCG(7, 11))
	for _, n := range []int{2, 4, 8, 38, 96} {
		for _, lengths := range [][]int{{151, 151, 151, 151, 151, 151, 151}, {0, 3, 2, 0, 10000}, {500000}} {
			var q []byte
			for _, k := range lengths {
				for range k {
					q = append(q, byte(32+rng.IntN(n)))
				}
			}
			a := makeAlphabet(q)
			adaptiveBytes, _ := rangeQuality(a, q, lengths, nil)
			for mode, b := range map[byte][]byte{rans: encodeRANS(a, q, lengths), adaptive: adaptiveBytes} {
				c := column{mode, len(q), b}
				got, err := decodeQuality(c, lengths)
				if err != nil || !bytes.Equal(q, got) {
					t.Fatalf("alphabet %d mode %d: %v", n, mode, err)
				}
				c.data = b[:len(b)-1]
				if _, err = decodeQuality(c, lengths); err == nil {
					t.Fatal("accepted truncated quality stream")
				}
			}
		}
	}
}
