package main

import (
	"bytes"
	"fmt"
	"math"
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
	b, _, _, err := parseBlock(payload, 2, ref, nCols)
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
	b, _, _, err := parseBlock(frame[8:8+le.Uint32(frame)], 2, ref, nCols)
	if err != nil || b.opts&mappedBases == 0 || b.cols[bases].size != 0 {
		t.Fatalf("mates escaped: opts %d, escaped bytes %d, %v", b.opts, b.cols[bases].size, err)
	}
	roundTrip(t, data, ref, mates[0].String(), mates[1].String())
}

// After 2^32 index builds the generation wraps. Buckets filled from a long
// window in an earlier cycle must not look live in a shorter window, where
// their chain offsets would point past the indexed bases.
func TestRescueGenerationWrap(t *testing.T) {
	rng := rand.New(rand.NewPCG(12, 5))
	random := func(n int) []byte {
		b := make([]byte, n)
		for i := range b {
			b[i] = "ACGT"[rng.IntN(4)]
		}
		return b
	}
	var x rescueIndex
	x.window = random(2*rescueWindow + 151)
	x.build()
	read := bytes.Clone(x.window[1800:1951])
	if d, m := x.best(read); d != 1800 || m != 0 {
		t.Fatalf("fixture: diagonal %d with %d mismatches", d, m)
	}
	// The first build after the wrap reuses generation 1, the long
	// window's own generation, so query after every build.
	x.generation = math.MaxUint32
	short := random(200)
	for _, generation := range []uint32{1, 2} {
		x.window = short
		x.build()
		if x.generation != generation {
			t.Fatalf("generation %d after wrap, want %d", x.generation, generation)
		}
		if d, _ := x.best(read); d >= 0 {
			t.Fatalf("generation %d matched a bucket from the earlier window at %d", generation, d)
		}
	}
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
	b, _, _, err := parseBlock(frame[8:8+le.Uint32(frame)], 2, ref, nCols)
	if err != nil || b.opts&mappedBases == 0 || b.cols[edits].size != 0 {
		t.Fatalf("second mate kept the repeat copy: opts %d, edit bytes %d, %v", b.opts, b.cols[edits].size, err)
	}
	roundTrip(t, data, ref, left, right)
}

// Positive shifts skip reference bases, negative shifts repeat them, and a
// cursor must never move before the prediction start.
func TestShiftedCopy(t *testing.T) {
	span := []byte("ABCDEFGHIJ")
	for _, tc := range []struct {
		events []shiftEvent
		want   string
		span   int
	}{
		{[]shiftEvent{{3, 2}}, "ABCFGH", 8},
		{[]shiftEvent{{3, -2}}, "ABCBCD", 4},
		{[]shiftEvent{{2, 1}, {4, -3}}, "ABDECD", 5},
		{[]shiftEvent{{5, -5}}, "ABCDEA", 5},
	} {
		n := shiftedSpan(len(tc.want), tc.events)
		dst := make([]byte, len(tc.want))
		shiftedCopy(dst, span[:n], tc.events)
		if n != tc.span || string(dst) != tc.want {
			t.Fatalf("%v: %q over %d bases, want %q over %d", tc.events, dst, n, tc.want, tc.span)
		}
	}
	if n := shiftedSpan(6, []shiftEvent{{2, -3}}); n != -1 {
		t.Fatalf("cursor before the start: span %d", n)
	}
}

// A single insertion or deletion breaks the ungapped extension, so these
// reads escaped before version 3. Both seed hits and mate rescue must now
// predict them with one shift event, on both strands.
func TestGappedPredictions(t *testing.T) {
	rng := rand.New(rand.NewPCG(6, 11))
	genome := make([]byte, 60000)
	for i := range genome {
		genome[i] = "ACGT"[rng.IntN(4)]
	}
	ref := testRef(t, ">ref\n"+string(genome)+"\n", true)
	var mates [2]strings.Builder
	indel := func(start, at, size int) []byte {
		if size > 0 {
			return append(bytes.Clone(genome[start:start+at]), genome[start+at+size:start+151+size]...)
		}
		read := append(bytes.Clone(genome[start:start+at]), bytes.Repeat([]byte("T"), -size)...)
		return append(read, genome[start+at:start+151+size]...)
	}
	for i := range 120 {
		start := 1000 + rng.IntN(50000)
		size := []int{1, -1, 3, -4, 9, -12}[i%6]
		at := 50 + rng.IntN(50)
		r1 := indel(start, at, size)
		r2 := bytes.Clone(genome[start+300 : start+451])
		if i%4 >= 2 {
			// Rescue: the first mate has no exact seed, only an indel and
			// substitutions next to its exactly seeded mate.
			r1, r2 = r2, indel(start, at, size)
			for k := 10; k < len(r2); k += 25 {
				r2[k] = complement[r2[k]]
			}
			r1, r2 = r2, r1
		}
		if i%2 == 1 {
			reverseComplement(r1)
		}
		if i%4 < 2 {
			guess := make([]byte, len(r1))
			p, err := ref.predict(r1, guess)
			// An insertion leaves its inserted bases as substitutions.
			if err != nil || p.shift == 0 || differences(r1, guess) > max(0, -size) {
				t.Fatalf("read %d: %+v %v", i, p, err)
			}
		}
		for m, seq := range [][]byte{r1, r2} {
			fmt.Fprintf(&mates[m], "@g%d/%d\n%s\n+\n%s\n", i, m+1, seq, strings.Repeat("I", len(seq)))
		}
	}
	data := archive(t, ref, mates[0].String(), mates[1].String())
	frame := data[len(magic)+2+32:]
	b, _, _, err := parseBlock(frame[8:8+le.Uint32(frame)], 2, ref, nCols)
	if err != nil || b.opts&mappedBases == 0 || b.cols[bases].size != 0 || b.cols[shifts].size == 0 {
		t.Fatalf("gapped reads escaped: opts %d, escaped bytes %d, shift bytes %d, %v", b.opts, b.cols[bases].size, b.cols[shifts].size, err)
	}
	roundTrip(t, data, ref, mates[0].String(), mates[1].String())
}

// Cross strand, shift direction and the encoder's largest shift with event
// positions from the first to the last read base, in the middle of a contig
// and touching both ends of one. Every read must round trip. Away from the
// contig ends, an event an anchor length from either read end must give an
// exact gapped guess. At the read ends or against a contig end, the encoder
// may fall back to substitutions or an escape instead.
func TestGappedRoundTripTable(t *testing.T) {
	rng := rand.New(rand.NewPCG(31, 4))
	// One contig per case, so DEFLATE cannot share bases between reads and
	// the mapped columns win. A shift of -16 at position 1 or 10 would read
	// before the prediction start, leaving 84 of the 96 combinations.
	const contigs, contigLength, n = 84, 400, 100
	genome := make([]byte, contigs*contigLength)
	var fa strings.Builder
	for i := range genome {
		genome[i] = "ACGT"[rng.IntN(4)]
	}
	for c := range contigs {
		fmt.Fprintf(&fa, ">c%d\n%s\n", c, genome[c*contigLength:(c+1)*contigLength])
	}
	ref := testRef(t, fa.String(), true)
	var reads strings.Builder
	contig := 0
	var gapped, escaped, fallback, startGapped, endGapped int
	for _, place := range []string{"contig start", "middle", "contig end"} {
		for _, shift := range []int{shiftRadius, -shiftRadius, 1, -1} {
			for _, at := range []int{1, shiftAnchor, n - shiftAnchor, n - 1} {
				events := []shiftEvent{{at, shift}}
				span := shiftedSpan(n, events)
				if span < 0 {
					continue
				}
				for _, reverse := range []bool{false, true} {
					low := contig * contigLength
					contig++
					q := map[string]int{"contig start": low, "middle": low + 150, "contig end": low + contigLength - span}[place]
					read := make([]byte, n)
					shiftedCopy(read, genome[q:q+span], events)
					if reverse {
						reverseComplement(read)
					}
					guess := make([]byte, n)
					p, err := ref.predict(read, guess)
					if err != nil {
						t.Fatal(err)
					}
					label := fmt.Sprintf("%s, shift %d at %d, reverse %v: %+v", place, shift, at, reverse, p)
					exact := p.position == q+1 && p.reverse == reverse && abs(p.shift) == abs(shift) && differences(read, guess) == 0
					switch {
					case exact:
						gapped++
						startGapped += btoi(place == "contig start")
						endGapped += btoi(place == "contig end")
					case place == "middle" && (at == shiftAnchor || at == n-shiftAnchor):
						t.Fatalf("%s: want an exact gapped guess", label)
					case p.position == 0:
						escaped++
					case p.shift != 0:
						t.Fatalf("%s: inexact gapped guess", label)
					default:
						fallback++
					}
					fmt.Fprintf(&reads, "@%d\n%s\n+\n%s\n", gapped+escaped+fallback, read, strings.Repeat("I", n))
				}
			}
		}
	}
	t.Logf("gapped %d (start %d, end %d), escaped %d, substitutions %d", gapped, startGapped, endGapped, escaped, fallback)
	if contig != contigs {
		t.Fatalf("%d cases for %d contigs", contig, contigs)
	}
	if startGapped == 0 || endGapped == 0 || escaped == 0 || fallback == 0 {
		t.Fatalf("table missed a case: gapped %d (start %d, end %d), escaped %d, substitutions %d", gapped, startGapped, endGapped, escaped, fallback)
	}
	data := archive(t, ref, reads.String())
	frame := data[len(magic)+2+32:]
	b, _, _, err := parseBlock(frame[8:8+le.Uint32(frame)], 1, ref, nCols)
	if err != nil || b.cols[shifts].size == 0 || b.cols[bases].size == 0 {
		t.Fatalf("shift bytes %d, escaped bytes %d, %v", b.cols[shifts].size, b.cols[bases].size, err)
	}
	roundTrip(t, data, ref, reads.String())
}

func btoi(b bool) int {
	if b {
		return 1
	}
	return 0
}

// Decode one gapped prediction from hand-built columns.
func TestGappedDecodeBounds(t *testing.T) {
	rng := rand.New(rand.NewPCG(9, 2))
	long := make([]byte, 400)
	for i := range long {
		long[i] = "ACGT"[rng.IntN(4)]
	}
	// Contig c starts at one-based position 23.
	ref := testRef(t, ">a\nACGTACGTAC\n>b\nGGGGCCCCAATT\n>c\n"+string(long)+"\n", false)
	decodeOne := func(op byte, position int, shiftData []byte, n int) (string, error) {
		var cols [nCols]cursor
		cols[flags].b = []byte{op}
		cols[absolute].b = le.AppendUint32(nil, uint32(position))
		cols[shifts].b = shiftData
		cols[events].b = []byte{0}
		var loc location
		seq := make([]byte, n)
		err := loc.decode(&cols, ref, seq, false)
		return string(seq), err
	}
	event := func(count int, pairs ...int) []byte {
		b := number(nil, count)
		for k := 0; k < len(pairs); k += 2 {
			b = delta(number(b, pairs[k]), pairs[k+1])
		}
		return b
	}
	// Contig b starts at one-based position 11. The event position is the
	// coded gap plus one: delete two reference bases after "GGGG".
	if s, err := decodeOne(5, 11, event(1, 3, 2), 6); err != nil || s != "GGGGCC" {
		t.Fatalf("forward deletion %q %v", s, err)
	}
	if s, err := decodeOne(5, 11, event(1, 3, 2), 8); err != nil || s != "GGGGCCAA" {
		t.Fatalf("forward deletion %q %v", s, err)
	}
	if s, err := decodeOne(6, 11, event(1, 4, -2), 6); err != nil || s != "CGCCCC" {
		t.Fatalf("reverse insertion %q %v", s, err)
	}
	// Largest accepted shifts, four events, and events at the first and last
	// read bases, against a cursor that walks the contig base by base.
	for _, tc := range []struct {
		events  []shiftEvent
		n       int
		reverse bool
	}{
		{[]shiftEvent{{70, maxShiftLength}}, 100, false},
		{[]shiftEvent{{70, maxShiftLength}}, 100, true},
		{[]shiftEvent{{70, -maxShiftLength}}, 100, false},
		{[]shiftEvent{{70, -maxShiftLength}}, 100, true},
		{[]shiftEvent{{1, 5}, {80, -64}, {100, 64}, {149, -3}}, 150, false},
		{[]shiftEvent{{1, -1}, {64, 64}, {65, -64}, {149, 64}}, 150, true},
	} {
		var data []byte
		previous := 0
		for _, e := range tc.events {
			data = append(data, event(0, e.at-previous-1, e.shift)[1:]...)
			previous = e.at
		}
		data = append(number(nil, len(tc.events)), data...)
		want := make([]byte, tc.n)
		cursor := 0
		for k := range want {
			for _, e := range tc.events {
				if e.at == k {
					cursor += e.shift
				}
			}
			want[k] = long[cursor]
			cursor++
		}
		op := byte(5)
		if tc.reverse {
			op = 6
			reverseComplement(want)
		}
		if s, err := decodeOne(op, 23, data, tc.n); err != nil || s != string(want) {
			t.Fatalf("%v reverse %v: %q %v, want %q", tc.events, tc.reverse, s, err, want)
		}
	}
	for _, tc := range []struct {
		label string
		data  []byte
		n     int
	}{
		{"no events", event(0), 6},
		{"too many events", event(5, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1), 12},
		{"zero shift", event(1, 3, 0), 6},
		{"long shift", event(1, 3, maxShiftLength+1), 6},
		{"position past read", event(1, 5, 1), 6},
		{"cursor before start", event(1, 1, -3), 6},
		{"past contig", event(1, 3, 7), 6},
		{"truncated", number(number(nil, 1), 3), 6},
	} {
		if _, err := decodeOne(5, 11, tc.data, tc.n); err == nil {
			t.Fatalf("accepted %s", tc.label)
		}
	}
	// Version 2 directories have no shift column, so gapped flags fail.
	if _, err := decodeOne(5, 11, nil, 6); err == nil {
		t.Fatal("accepted a gapped flag without shift data")
	}
}
