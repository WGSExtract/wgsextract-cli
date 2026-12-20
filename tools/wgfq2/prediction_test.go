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

// A mate with a substitution every 20 bases has no exact 31-mer seed, so
// only the window search around its predicted mate can place it, on either
// strand, and only inside the mate's contig.
func TestRescueMissedMate(t *testing.T) {
	rng := rand.New(rand.NewPCG(3, 9))
	genome := make([]byte, 30000)
	for i := range genome {
		genome[i] = "ACGT"[rng.IntN(4)]
	}
	ref := testRef(t, ">first\n"+string(genome[:9000])+"\n>second\n"+string(genome[9000:])+"\n", true)
	var mates [2]strings.Builder
	for i := range 200 {
		start := 9000 + rng.IntN(20000)
		r1 := bytes.Clone(genome[start : start+151])
		r2 := bytes.Clone(genome[start+250 : start+401])
		for k := 7; k < len(r2); k += 20 {
			r2[k] = "CGTA"[baseRank[r2[k]]]
		}
		if i%2 == 0 {
			reverseComplement(r2)
		}
		guess := make([]byte, len(r2))
		if p, err := ref.predict(r2, guess); err != nil || p.position != 0 {
			t.Fatalf("seeded a mutated mate: %+v %v", p, err)
		}
		p, err := ref.rescue(r2, guess, start+1)
		if err != nil || p.position != start+251 || p.reverse != (i%2 == 0) {
			t.Fatalf("rescue %d: %+v %v, want %d", i, p, err, start+251)
		}
		for m, seq := range [][]byte{r1, r2} {
			fmt.Fprintf(&mates[m], "@r%d/%d\n%s\n+\n%s\n", i, m+1, seq, strings.Repeat("I", len(seq)))
		}
	}
	// The window must not cross into the previous contig.
	r2 := bytes.Clone(genome[8900:9051])
	if p, err := ref.rescue(r2, make([]byte, len(r2)), 9001); err != nil || p.position != 0 {
		t.Fatalf("rescued across a contig: %+v %v", p, err)
	}
	data := archive(t, ref, mates[0].String(), mates[1].String())
	frame := data[len(magic)+2+32:]
	b, _, _, err := parseBlock(frame[8:8+le.Uint32(frame)], 2, ref)
	if err != nil || b.opts&mappedBases == 0 || b.cols[bases].size != 0 {
		t.Fatalf("mates escaped: opts %d, escaped bytes %d, %v", b.opts, b.cols[bases].size, err)
	}
	roundTrip(t, data, ref, mates[0].String(), mates[1].String())
}

// A later repeat copy wins the sampled seed slots, so the seed hit for the
// second mate is far away with two substitutions. The encoder must prefer
// the exact copy next to the first mate.
func TestRepeatHitMovesNextToMate(t *testing.T) {
	rng := rand.New(rand.NewPCG(4, 17))
	genome := make([]byte, 40000)
	for i := range genome {
		genome[i] = "ACGT"[rng.IntN(4)]
	}
	far := 10300 + 18*1000
	copy(genome[far:far+151], genome[10300:10451])
	genome[far+140], genome[far+145] = complement[genome[far+140]], complement[genome[far+145]]
	ref := testRef(t, ">ref\n"+string(genome)+"\n", true)
	r1, r2 := genome[10000:10151], bytes.Clone(genome[10300:10451])
	if p, err := ref.predict(r2, make([]byte, len(r2))); err != nil || p.position != far+1 {
		t.Fatalf("fixture seed hit %+v %v, want the far copy %d", p, err, far+1)
	}
	left := fmt.Sprintf("@p/1\n%s\n+\n%s\n", r1, strings.Repeat("I", len(r1)))
	right := fmt.Sprintf("@p/2\n%s\n+\n%s\n", r2, strings.Repeat("I", len(r2)))
	data := archive(t, ref, left, right)
	frame := data[len(magic)+2+32:]
	b, _, _, err := parseBlock(frame[8:8+le.Uint32(frame)], 2, ref)
	if err != nil || b.opts&mappedBases == 0 || b.cols[edits].size != 0 {
		t.Fatalf("second mate kept the repeat copy: opts %d, edit bytes %d, %v", b.opts, b.cols[edits].size, err)
	}
	roundTrip(t, data, ref, left, right)
}
