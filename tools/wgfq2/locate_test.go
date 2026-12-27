package main

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"runtime"
	"strings"
	"testing"
)

func randomBases(rng *rand.Rand, n int, alphabet string) []byte {
	b := make([]byte, n)
	for i := range b {
		b[i] = alphabet[rng.IntN(len(alphabet))]
	}
	return b
}

// The word-at-a-time score must equal a byte comparison of the oriented
// read, or exceed the limit exactly when that comparison does.
func TestMismatchesMatchByteOracle(t *testing.T) {
	rng := rand.New(rand.NewPCG(1, 6))
	for range 20000 {
		ref := randomBases(rng, 8+rng.IntN(160), "ACGTACGTACGTN")
		read := bytes.Clone(ref)
		for range rng.IntN(20) {
			read[rng.IntN(len(read))] = "ACGTN"[rng.IntN(5)]
		}
		want := differences(read, ref)
		flipped := rng.IntN(2) == 1
		if flipped {
			reverseComplement(read)
		}
		limit := rng.IntN(25)
		if got := mismatches(read, ref, flipped, limit); got != want && (got <= limit || want <= limit) {
			t.Fatalf("%d bases, flipped %v, limit %d: %d mismatches, want %d", len(ref), flipped, limit, got, want)
		}
	}
}

// sampledSeed recomputes one window from scratch.
func sampledSeed(b []byte) bool {
	var forward, backward uint64
	for i, c := range b {
		v := bytes.IndexByte([]byte("ACGT"), c)
		if v < 0 {
			return false
		}
		forward = forward<<2 | uint64(v)
		backward |= uint64(3-v) << (2 * i)
	}
	return min(forward, backward)*0x9e3779b97f4a7c15>>(64-seedSample) == 0
}

// The rolling block scan must find exactly the windows that sampling each one
// from scratch does, with the same side for both strands of a text.
func TestSeedScanMatchesWindowRecomputation(t *testing.T) {
	rng := rand.New(rand.NewPCG(5, 21))
	text := randomBases(rng, 3*seedBlock+77, "ACGT")
	for range 60 {
		text[rng.IntN(len(text))] = "Nax"[rng.IntN(3)]
	}
	var s seedScan
	scan := func(text []byte) (found []seed) {
		s.each(text, func(b []seed) { found = append(found, b...) })
		return found
	}
	found := scan(text)
	k := 0
	for at := range len(text) - seedLength + 1 {
		if sampledSeed(text[at : at+seedLength]) {
			if k == len(found) || found[k].at() != at {
				t.Fatalf("seed %d is not at %d", k, at)
			}
			k++
		}
	}
	if k != len(found) || k < 200 {
		t.Fatalf("%d seeds, want %d", len(found), k)
	}
	reverseComplement(text)
	for i, f := range scan(text) {
		if g := found[k-1-i]; f.key != g.key || f.reverse() == g.reverse() || f.at() != len(text)-seedLength-g.at() {
			t.Fatalf("seed %d changed on the reverse strand", i)
		}
	}
}

// A seed over repeatLimit copies must be thinned, so that satellites do not
// take most of the encode time, and its reads must still be placed.
func TestRepeatedSeedsAreThinned(t *testing.T) {
	rng := rand.New(rand.NewPCG(8, 2))
	unit := randomBases(rng, 171, "ACGT")
	unique := randomBases(rng, 100000, "ACGT")
	ref := testRef(t, ">a\n"+string(unique)+strings.Repeat(string(unit), 20000)+"\n")
	read := append(bytes.Clone(unit[60:]), unit[:40]...)
	b := &batch{lengths: []int{len(read), 151}, bases: append(read, unique[5000:5151]...)}
	placed, err := ref.locate([]*batch{b}, func() bool { return false })
	if err != nil {
		t.Fatal(err)
	}
	if p := placed[0][0]; p.mismatches() != 0 {
		t.Fatalf("repeat read has %d mismatches", p.mismatches())
	}
	if p := placed[0][1]; p != newPlacement(0, 5001, false) {
		t.Fatalf("unique read placed at %d", p.position())
	}
	var s seedScan
	s.each(unit, func(found []seed) {
		for _, f := range found {
			if ref.repeats.level(seedHash(f.key)) < 4 {
				t.Fatal("a seed with 20000 copies was not thinned")
			}
		}
	})
}

// Placements must equal an exhaustive search of every diagonal that shares
// one of its picked seeds with the read, on both strands and inside one contig. The
// contigs cross chunk seams, and repeats make ties and close seconds.
func TestLocateMatchesExhaustiveSearch(t *testing.T) {
	rng := rand.New(rand.NewPCG(7, 14))
	unit := randomBases(rng, 400, "ACGT")
	var contigs [][]byte
	var fa strings.Builder
	for c, n := range []int{30, 500, scanBases + 5000, 2000} {
		b := randomBases(rng, n, "ACGT")
		for at := 0; at+len(unit) < n; at += len(unit) + 150 + rng.IntN(n) {
			copy(b[at:], unit)
			b[at+rng.IntN(len(unit))] = 'N'
			b[at+rng.IntN(len(unit))] = 'A'
		}
		if n > scanBases {
			copy(b[scanBases-200:], unit)
		}
		contigs = append(contigs, b)
		fmt.Fprintf(&fa, ">c%d\n%s\n", c, b)
	}
	ref := testRef(t, fa.String())
	b := &batch{}
	for i := range 300 {
		c := contigs[1+rng.IntN(3)]
		n := 31 + rng.IntN(120)
		at := rng.IntN(len(c) - n)
		if i%3 == 0 && len(c) > scanBases {
			at = scanBases - 200 + rng.IntN(300)
		}
		read := bytes.Clone(c[at : at+n])
		for range rng.IntN(5) {
			read[rng.IntN(n)] = "ACGT"[rng.IntN(4)]
		}
		if i%2 == 1 {
			reverseComplement(read)
		}
		b.lengths = append(b.lengths, n)
		b.bases = append(b.bases, read...)
	}
	placed, err := ref.locate([]*batch{b}, func() bool { return false })
	if err != nil {
		t.Fatal(err)
	}
	var picker seedPicker
	at, hits, ties := 0, 0, 0
	for i, n := range b.lengths {
		read := b.bases[at : at+n]
		at += n
		want := unplaced
		reversed := bytes.Clone(read)
		reverseComplement(reversed)
		for strand, seq := range [][]byte{read, reversed} {
			var offsets []int
			for _, s := range picker.pick(read, ref.repeats) {
				o := s.at()
				if strand == 1 {
					o = n - seedLength - o
				}
				offsets = append(offsets, o)
			}
			low := 0
			for _, c := range contigs {
				for _, o := range offsets {
					for from := 0; ; from++ {
						k := bytes.Index(c[from:], seq[o:o+seedLength])
						if k < 0 {
							break
						}
						from += k
						if start := from - o; start >= 0 && start+n <= len(c) {
							p := newPlacement(differences(seq, c[start:start+n]), low+start+1, strand == 1)
							if p != want && p.mismatches() == want.mismatches() {
								ties++
							}
							want = min(want, p)
						}
					}
				}
				low += len(c)
			}
		}
		if got := placed[0][i]; got != want {
			t.Fatalf("read %d: %d mismatches at %d, want %d at %d", i, got.mismatches(), got.position(), want.mismatches(), want.position())
		}
		if want != unplaced {
			hits++
		}
	}
	if hits < 200 || ties < 20 {
		t.Fatalf("fixture has %d placed reads and %d ties", hits, ties)
	}
}

// Blocks placed one at a time and all together, on one worker and on
// several, must give the same archive.
func TestArchiveIndependentOfGroupSize(t *testing.T) {
	defer runtime.GOMAXPROCS(runtime.GOMAXPROCS(0))
	rng := rand.New(rand.NewPCG(19, 2))
	genome := randomBases(rng, 50000, "ACGT")
	ref := testRef(t, ">a\n"+string(genome)+"\n")
	var reads strings.Builder
	for i := range 170000 {
		at := rng.IntN(len(genome) - 151)
		fmt.Fprintf(&reads, "@r%d\n%s\n+\n%s\n", i, genome[at:at+151], strings.Repeat("F", 151))
	}
	if reads.Len() < 2*maxBlock {
		t.Fatal("fixture needs three blocks")
	}
	var want []byte
	for _, tc := range []struct{ group, procs int }{{1, 1}, {defaultGroup, 1}, {2 * maxBlock, 3}} {
		ref.groupBytes = tc.group
		runtime.GOMAXPROCS(tc.procs)
		data := archive(t, ref, reads.String())
		if want == nil {
			want = data
		} else if !bytes.Equal(data, want) {
			t.Fatalf("group of %d bytes on %d workers changed the archive", tc.group, tc.procs)
		}
	}
	roundTrip(t, want, ref, reads.String())
}

// Long reads are never predicted, so they must not cost a reference pass,
// even with a few short reads among them. The closed file proves it.
func TestLongReadsSkipReferencePass(t *testing.T) {
	rng := rand.New(rand.NewPCG(3, 3))
	genome := randomBases(rng, 20000, "ACGT")
	ref := testRef(t, ">a\n"+string(genome)+"\n")
	ref.file.Close()
	record := func(seq []byte) string {
		return fmt.Sprintf("@r\n%s\n+\n%s\n", seq, strings.Repeat("5", len(seq)))
	}
	archive(t, ref, record(genome)+record(genome[:200]))
	if err := encode([]io.Reader{strings.NewReader(record(genome[:200]))}, io.Discard, ref); err == nil {
		t.Fatal("short reads did not read the reference")
	}
}

// A failed encode must stop a reference pass at the next chunk.
func TestLocateStops(t *testing.T) {
	genome := randomBases(rand.New(rand.NewPCG(5, 8)), 5000, "ACGT")
	ref := testRef(t, ">a\n"+string(genome)+"\n")
	b := &batch{lengths: []int{151}, bases: genome[:151]}
	if _, err := ref.locate([]*batch{b}, func() bool { return true }); !errors.Is(err, errScanStopped) {
		t.Fatalf("error %v, want %v", err, errScanStopped)
	}
}
