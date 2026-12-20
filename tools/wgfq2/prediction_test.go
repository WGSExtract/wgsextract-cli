package main

import (
	"bytes"
	"fmt"
	"math/rand/v2"
	"strings"
	"testing"
)

func TestMappedPairs(t *testing.T) {
	rng := rand.New(rand.NewPCG(8, 13))
	genome := make([]byte, 40000)
	for i := range genome {
		genome[i] = "ACGT"[rng.IntN(4)]
	}
	var mate [2]strings.Builder
	for i := 0; i < 1000; i++ {
		start := rng.IntN(len(genome) - 400)
		for m := 0; m < 2; m++ {
			seq := bytes.Clone(genome[start+120*m : start+120*m+151])
			if m == 1 {
				reverseComplement(seq)
			}
			seq[14] = 'n'
			seq[100] = 'R'
			if i%41 == 0 {
				seq = []byte("acgt!NNN")
			}
			fmt.Fprintf(&mate[m], "@instrument:123:%d:%d %d:N:0:tag\r\n%s\n+\r\n%s\n", i*499%37001, i, m+1, seq, strings.Repeat("#", len(seq)))
		}
	}
	ref := testRef(t, ">other\nACGT\n>ref\n"+string(genome), true)
	data := archive(t, ref, mate[0].String(), mate[1].String())
	frame := data[len(magic)+2+32:]
	payload := frame[8 : 8+le.Uint32(frame)]
	b, _, _, err := parseBlock(payload, 2, ref)
	if err != nil {
		t.Fatal(err)
	}
	if b.opts != mappedBases|tokenNames || b.cols[relative].size == 0 || b.cols[edits].size == 0 || b.cols[bases].size == 0 {
		t.Fatal("fixture missed predictions, name tokens, edits or escapes")
	}
	var wrapped strings.Builder
	wrapped.WriteString(">other\r\nACGT\r\n>ref new description\r\n")
	for i := 0; i < len(genome); i += 71 {
		wrapped.Write(genome[i:min(i+71, len(genome))])
		wrapped.WriteString("\r\n")
	}
	roundTrip(t, data, testRef(t, wrapped.String(), false), mate[0].String(), mate[1].String())
}

func TestHeaderTokens(t *testing.T) {
	var raw [nCols][]byte
	var encoder, decoder nameState
	headers := []string{"@ERR1.5 a:1:2:3/1\r\n", "@ERR1.4 a:3:2:1/1\n", "@opaque:1:02:3 1:\n", "@a:1:2:3 1:same\n", "@a:1:2:3 2:same\n"}
	for i, h := range headers {
		var first []byte
		if i == 4 {
			first = []byte(headers[3])
		}
		encoder.encode(&raw, []byte(h), first)
	}
	var cols [nCols]cursor
	for id, b := range raw {
		cols[id].b = b
	}
	for i, h := range headers {
		var first []byte
		if i == 4 {
			first = []byte(headers[3])
		}
		if cols[names].b[0] != "EE!C="[i] {
			t.Fatal("unexpected name mode")
		}
		name, err := decoder.decode(&cols, first, nil)
		if err != nil || string(name) != h {
			t.Fatalf("%q: %v", name, err)
		}
	}
}

// The rolling sampler must store exactly what recomputing every sampled
// window from scratch stores, including the last-wins order of collisions.
func TestAddSeedsMatchesWindowRecomputation(t *testing.T) {
	rng := rand.New(rand.NewPCG(5, 21))
	b := make([]byte, 20000)
	for i := range b {
		b[i] = "ACGT"[rng.IntN(4)]
		if rng.IntN(150) == 0 {
			b[i] = "Nax"[rng.IntN(3)]
		}
	}
	got := reference{seeds: make([]uint64, 1024)}
	got.addSeeds(b, 77)
	want := make([]uint64, 1024)
	for i := 0; i+seedLength <= len(b); i += seedStride {
		var key uint64
		var invalid byte
		for _, c := range b[i : i+seedLength] {
			invalid |= baseRank[c]
			key = key<<2 | uint64(baseRank[c])
		}
		if invalid < 4 {
			h := seedHash(key)
			want[int(h)&(len(want)-1)] = h&0xffffffff00000000 | uint64(77+i+1)
		}
	}
	filled := 0
	for i := range want {
		if got.seeds[i] != want[i] {
			t.Fatalf("slot %d: %x, want %x", i, got.seeds[i], want[i])
		}
		if want[i] != 0 {
			filled++
		}
	}
	if filled < 100 {
		t.Fatalf("only %d seeds sampled", filled)
	}
}
