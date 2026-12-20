package main

import (
	"bytes"
	"encoding/hex"
	"fmt"
	"hash/crc32"
	"io"
	"math/rand/v2"
	"os"
	"strings"
	"testing"
)

// Independently assembled literal columns, including duplicate /1 and /2
// identifiers, opaque separators, IUPAC, mixed endings and an empty read.
// edge3.hex is the current version; edge.hex is the same block in version
// 2, without the shift column, which restore still accepts.
func golden(t testing.TB) []byte { return goldenFile(t, "testdata/edge3.hex") }

func goldenFile(t testing.TB, path string) []byte {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	data, err := hex.DecodeString(strings.Join(strings.Fields(string(b)), ""))
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func TestGoldenEdge(t *testing.T) {
	roundTrip(t, golden(t), nil, left, right)
	roundTrip(t, goldenFile(t, "testdata/edge.hex"), nil, left, right)
}

func TestCorruptedArchive(t *testing.T) {
	for _, path := range []string{"testdata/edge3.hex", "testdata/edge.hex"} {
		t.Run(path, func(t *testing.T) { corruptGolden(t, goldenFile(t, path)) })
	}
}

func corruptGolden(t *testing.T, data []byte) {
	reject := func(b []byte, label string, i int) {
		t.Helper()
		if err := decode(bytes.NewReader(b), []io.Writer{io.Discard, io.Discard}, nil); err == nil {
			t.Fatalf("accepted %s at %d", label, i)
		}
	}
	for i := range data {
		reject(data[:i], "truncation", i)
		data[i] ^= 1
		reject(data, "bit flip", i)
		data[i] ^= 1
	}
	reject(append(data, 0), "trailing byte", len(data))
	const header = len(magic) + 2
	frame := data[header:]
	n := le.Uint32(frame)
	for _, size := range []uint32{maxPayload + 1, maxEncodedBlock + 1, 0xffffffff} {
		le.PutUint32(frame, size)
		reject(data, "oversize payload", int(size))
	}
	le.PutUint32(frame, n)
	// Repair CRC to exercise the inner validation, not merely the envelope.
	for _, tc := range []struct {
		offset, value int
		label         string
	}{
		{0, maxRecords + 1, "record count"},
		{4, maxBlock + 1, "expansion"},
		{8, 2, "missing reference"},
		{9, 3, "column ID"},
		{10, 99, "mode"},
		{11, 5, "column count"},
		{15, maxBlock + 1, "column size"},
		{19, 0xffffffff, "stored size"},
		{23, maxLine, "read length"},
		{24, 0, "premature end"},
	} {
		b := bytes.Clone(data)
		f := b[header:]
		payload := f[8 : 8+n]
		if tc.offset == 23 {
			copy(payload[tc.offset:], number(nil, tc.value))
		} else if tc.offset == 8 || tc.offset == 9 || tc.offset == 10 || tc.offset == 24 {
			payload[tc.offset] = byte(tc.value)
		} else {
			le.PutUint32(payload[tc.offset:], uint32(tc.value))
		}
		le.PutUint32(f[4:], crc32.ChecksumIEEE(payload))
		reject(b, tc.label, tc.offset)
	}
}

func TestBadFASTQ(t *testing.T) {
	for _, s := range []string{"@x\nT\n+\n", "@x\nAC\n+\n!\n", "@x\nT\n-\n!\n", "x\nT\n+\n!\n"} {
		if err := encode([]io.Reader{strings.NewReader(s)}, io.Discard, nil); err == nil {
			t.Fatal("accepted malformed record")
		}
	}
	for _, pair := range [][2]string{
		{left, ""},
		{"", right},
		{left, left},
		{"@a 2:x\nT\n+\n!\n", "@a 2:x\nT\n+\n!\n"},
		{"@x\nT\n+\n!\n", "@y\nT\n+\n!\n"},
	} {
		if err := encode([]io.Reader{strings.NewReader(pair[0]), strings.NewReader(pair[1])}, io.Discard, nil); err == nil {
			t.Fatal("accepted malformed FASTQ pair")
		}
	}
}

func TestBlockLimits(t *testing.T) {
	const rec = "@x\nT\n+\n!\n"
	s := strings.Repeat(rec, maxRecords+1)
	roundTrip(t, archive(t, nil, s, s), nil, s, s)
	line := strings.Repeat("A", maxLine-1) + "\n"
	big := "@x\n" + line + "+\n" + line
	if err := encode([]io.Reader{strings.NewReader(big), strings.NewReader(big)}, io.Discard, nil); err == nil {
		t.Fatal("accepted oversized pair")
	}
	if err := encode([]io.Reader{strings.NewReader("@" + line + "A\n+\n!\n")}, io.Discard, nil); err == nil {
		t.Fatal("accepted oversized line")
	}
	count := 0
	if err := readBatches([]io.Reader{strings.NewReader(big + big)}, func(b *batch) error {
		count++
		if b.size != len(big) {
			t.Fatal("did not split by size")
		}
		return nil
	}); err != nil || count != 2 {
		t.Fatalf("blocks=%d: %v", count, err)
	}
}

// A small fixed reference with pairs that use every mapped form: absolute
// and relative coordinates on both strands, substitutions, escapes and
// gapped predictions, so mutations reach the mapped column decoder.
func mappedFuzzSeed(tb testing.TB) (*reference, []byte) {
	rng := rand.New(rand.NewPCG(2, 7))
	genome := make([]byte, 3000)
	for i := range genome {
		genome[i] = "ACGT"[rng.IntN(4)]
	}
	ref := testRef(tb, ">a\n"+string(genome[:400])+"\n>b\n"+string(genome[400:])+"\n", true)
	var mates [2]strings.Builder
	for i := range 16 {
		start := 400 + 37*i
		r1 := bytes.Clone(genome[start : start+100])
		r2 := append(bytes.Clone(genome[start+300:start+340]), genome[start+340+i%3+1:start+401+i%3]...)
		if i%4 == 1 {
			r2 = append(append(bytes.Clone(genome[start+300:start+360]), "TT"...), genome[start+360:start+398]...)
		}
		if i%2 == 1 {
			reverseComplement(r2)
		}
		r1[20+i] = complement[r1[20+i]]
		if i == 5 {
			r1 = []byte("NNNNACGTNN")
		}
		for m, seq := range [][]byte{r1, r2} {
			fmt.Fprintf(&mates[m], "@f%d/%d\n%s\n+\n%s\n", i, m+1, seq, strings.Repeat("I", len(seq)))
		}
	}
	data := archive(tb, ref, mates[0].String(), mates[1].String())
	frame := data[len(magic)+2+32:]
	payload := frame[8 : 8+le.Uint32(frame)]
	b, _, _, err := parseBlock(payload, 2, ref, nCols)
	if err != nil || b.opts&mappedBases == 0 || b.cols[shifts].size == 0 || b.cols[relative].size == 0 || b.cols[edits].size == 0 || b.cols[bases].size == 0 {
		tb.Fatalf("mapped fuzz seed misses a form: opts %d, shift %d, relative %d, edit %d, escape %d bytes, %v",
			b.opts, b.cols[shifts].size, b.cols[relative].size, b.cols[edits].size, b.cols[bases].size, err)
	}
	var r restoration
	if err := r.expand(payload, 2, ref, nCols); err != nil {
		tb.Fatal(err)
	}
	if _, err := r.write([]io.Writer{io.Discard, io.Discard}, ref); err != nil {
		tb.Fatal(err)
	}
	return ref, payload
}

// Mutate an already unframed block: the CRC cannot hide parser bugs here.
// Each input runs with and without the fixed reference.
func FuzzBlock(f *testing.F) {
	reads := strings.Repeat("@x\nACGTAACC\n+\nF#:,F#:,\n", 100)
	for _, data := range [][]byte{golden(f), archive(f, nil, reads, reads)} {
		frame := data[len(magic)+2:]
		f.Add(frame[8 : 8+le.Uint32(frame)])
	}
	ref, mapped := mappedFuzzSeed(f)
	f.Add(mapped)
	f.Fuzz(func(t *testing.T, payload []byte) {
		for _, r := range []*reference{nil, ref} {
			var b restoration
			if err := b.expand(payload, 2, r, nCols); err == nil {
				_, _ = b.write([]io.Writer{io.Discard, io.Discard}, r)
			}
		}
	})
}
