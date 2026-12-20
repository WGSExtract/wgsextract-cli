package main

import (
	"bytes"
	"encoding/hex"
	"hash/crc32"
	"io"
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

// Mutate an already unframed block: the CRC cannot hide parser bugs here.
func FuzzBlock(f *testing.F) {
	reads := strings.Repeat("@x\nACGTAACC\n+\nF#:,F#:,\n", 100)
	for _, data := range [][]byte{golden(f), archive(f, nil, reads, reads)} {
		frame := data[len(magic)+2:]
		f.Add(frame[8 : 8+le.Uint32(frame)])
	}
	f.Fuzz(func(t *testing.T, payload []byte) {
		var r restoration
		if err := r.expand(payload, 2, nil, nCols); err == nil {
			_, _ = r.write([]io.Writer{io.Discard, io.Discard}, nil)
		}
	})
}
