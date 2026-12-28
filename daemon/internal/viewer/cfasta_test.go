package viewer

import (
	"bytes"
	"compress/gzip"
	"encoding/binary"
	"fmt"
	"os"
	"path/filepath"
	"testing"
)

func cfastaTestFile(t *testing.T, data []byte) *os.File {
	t.Helper()
	f, err := os.CreateTemp(t.TempDir(), "slice")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { f.Close() })
	if _, err := f.Write(data); err != nil {
		t.Fatal(err)
	}
	return f
}

func TestReadCfastaSliceRejectsTruncatedSequence(t *testing.T) {
	data := []byte(">chr1\nACGT\n")
	fai := cfastaTestFile(t, []byte("chr1\t8\t6\t8\t9\n"))
	got, err := ReadCfastaSlice(cfastaTestFile(t, data), int64(len(data)), fai, nil, "sample.cfa", "chr1", 0, 8)
	if err == nil || got != nil {
		t.Fatalf("truncated sequence returned a successful window: %+v", got)
	}
}

func TestReadCfastaSlicePlainAndInsertions(t *testing.T) {
	dir := t.TempDir()
	cfaPath := filepath.Join(dir, "sample.cfa")
	faiPath := cfaPath + ".fai"

	// >chr1 [LN=10]\nACGTaRY-BN\n>chr1_5 [LN=2] [anchor=chr1:5]\nVV\n
	hdr1 := ">chr1 [LN=10]\n"
	seq1 := "ACGTaRY-BN\n"
	hdr2 := ">chr1_5 [LN=2] [anchor=chr1:5]\n"
	seq2 := "VV\n"
	content := hdr1 + seq1 + hdr2 + seq2
	if err := os.WriteFile(cfaPath, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	fai := "chr1\t10\t" +
		itoa(len(hdr1)) + "\t10\t11\n" +
		"chr1_5\t2\t" +
		itoa(len(hdr1)+len(seq1)+len(hdr2)) + "\t2\t3\n"
	if err := os.WriteFile(faiPath, []byte(fai), 0o600); err != nil {
		t.Fatal(err)
	}

	df, err := os.Open(cfaPath)
	if err != nil {
		t.Fatal(err)
	}
	defer df.Close()
	ff, err := os.Open(faiPath)
	if err != nil {
		t.Fatal(err)
	}
	defer ff.Close()
	st, _ := df.Stat()

	got, err := ReadCfastaSlice(df, st.Size(), ff, nil, "sample.cfa", "chr1", 0, 10)
	if err != nil {
		t.Fatalf("ReadCfastaSlice: %v", err)
	}
	if got.Mode != "bases" || got.Symbols != "ACGTaRY-BN" {
		t.Fatalf("unexpected slice: %+v", got)
	}
	if len(got.Insertions) != 1 {
		t.Fatalf("expected 1 insertion, got %+v", got.Insertions)
	}
	ins := got.Insertions[0]
	if ins.Pos != 5 || ins.Seq != "VV" || ins.A1 != "TT" || ins.A2 != "" {
		t.Fatalf("unexpected insertion: %+v", ins)
	}

	// Alias lookup ("1" -> "chr1")
	gotAlias, err := ReadCfastaSlice(df, st.Size(), ff, nil, "sample.cfa", "1", 2, 6)
	if err != nil {
		t.Fatalf("alias slice: %v", err)
	}
	if gotAlias.Symbols != "GTaR" || len(gotAlias.Insertions) != 1 || gotAlias.Insertions[0].Pos != 5 {
		t.Fatalf("unexpected alias slice: %+v", gotAlias)
	}
}

func TestReadCfastaSliceRejectsDamagedInsertionBlock(t *testing.T) {
	first := minimalBGZF(t, ">chr1\na\n")
	var gzi bytes.Buffer
	if err := binary.Write(&gzi, binary.LittleEndian, [3]uint64{1, uint64(len(first)), 8}); err != nil {
		t.Fatal(err)
	}
	data := append(first, []byte("damaged insertion block")...)
	fai := cfastaTestFile(t, []byte("chr1\t1\t6\t1\t2\nchr1_1\t2\t16\t2\t3\n"))
	got, err := ReadCfastaSlice(cfastaTestFile(t, data), int64(len(data)), fai, cfastaTestFile(t, gzi.Bytes()), "sample.cfa.gz", "chr1", 0, 1)
	if err == nil || got != nil {
		t.Fatalf("unreadable insertion returned a successful slice: %+v", got)
	}
}

func TestReadCfastaSliceBGZF(t *testing.T) {
	dir := t.TempDir()
	gzPath := filepath.Join(dir, "sample.cfa.gz")
	faiPath := gzPath + ".fai"
	gziPath := gzPath + ".gzi"

	hdr1 := ">chr1 [LN=8]\n"
	seq1 := "ACgTR=BN\n"
	hdr2 := ">chr1_3 [LN=2] [anchor=chr1:3]\n"
	seq2 := "GG\n"
	hdr3 := ">chr1_6 [LN=1] [anchor=chr1:6]\n"
	seq3 := "B\n"
	plain := hdr1 + seq1 + hdr2 + seq2 + hdr3 + seq3

	var gzBuf bytes.Buffer
	gw := gzip.NewWriter(&gzBuf)
	if _, err := gw.Write([]byte(plain)); err != nil {
		t.Fatal(err)
	}
	if err := gw.Close(); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(gzPath, gzBuf.Bytes(), 0o600); err != nil {
		t.Fatal(err)
	}
	// Empty GZI (0 extra blocks beyond offset 0,0)
	var gziBuf bytes.Buffer
	_ = binary.Write(&gziBuf, binary.LittleEndian, uint64(0))
	if err := os.WriteFile(gziPath, gziBuf.Bytes(), 0o600); err != nil {
		t.Fatal(err)
	}
	off1 := len(hdr1)
	off2 := off1 + len(seq1) + len(hdr2)
	off3 := off2 + len(seq2) + len(hdr3)
	fai := "chr1\t8\t" + itoa(off1) + "\t8\t9\n" +
		"chr1_3\t2\t" + itoa(off2) + "\t2\t3\n" +
		"chr1_6\t1\t" + itoa(off3) + "\t1\t2\n"
	if err := os.WriteFile(faiPath, []byte(fai), 0o600); err != nil {
		t.Fatal(err)
	}

	df, _ := os.Open(gzPath)
	defer df.Close()
	ff, _ := os.Open(faiPath)
	defer ff.Close()
	gf, _ := os.Open(gziPath)
	defer gf.Close()
	st, _ := df.Stat()

	got, err := ReadCfastaSlice(df, st.Size(), ff, gf, "sample.cfa.gz", "chr1", 0, 8)
	if err != nil {
		t.Fatalf("ReadCfastaSlice bgzf: %v", err)
	}
	if got.Symbols != "ACgTR=BN" {
		t.Fatalf("unexpected bgzf symbols: %q", got.Symbols)
	}
	if len(got.Insertions) != 2 {
		t.Fatalf("expected 2 insertions, got %+v", got.Insertions)
	}
	if got.Insertions[0].Pos != 3 || got.Insertions[0].A1 != "GG" || got.Insertions[0].A2 != "GG" {
		t.Fatalf("unexpected ins[0]: %+v", got.Insertions[0])
	}
	if got.Insertions[1].Pos != 6 || got.Insertions[1].A1 != "A" || got.Insertions[1].A2 != "" {
		t.Fatalf("unexpected ins[1]: %+v", got.Insertions[1])
	}
}

type damagedBfa struct{}

func (damagedBfa) totalSize() (int64, error) { return (1 << 30) + 12, nil }

func (damagedBfa) readAt(offset, length int64) ([]byte, error) {
	if offset == 1<<30 {
		return append(make([]byte, 8), "BFAI"...), nil
	}
	if length > 1<<20 {
		return nil, fmt.Errorf("unbounded read of %d bytes", length)
	}
	buf := make([]byte, length)
	binary.LittleEndian.PutUint32(buf, ^uint32(0))
	return buf, nil
}

func TestBfaRejectsImpossibleCountBeforeReadingFooter(t *testing.T) {
	if _, err := readBfaFooter(damagedBfa{}); err == nil || err.Error() != "invalid BFAI contig count" {
		t.Fatalf("expected invalid contig count, got %v", err)
	}
}

func TestReadCfastaSliceBfaFooter(t *testing.T) {
	dir := t.TempDir()
	bfaPath := filepath.Join(dir, "sample.bfa")

	var buf bytes.Buffer
	buf.Write([]byte{'B', 'F', 'A', 1})
	_ = binary.Write(&buf, binary.LittleEndian, uint32(0))

	// Contig 1: chr1 -> A (0x00), c (0x85), R (0x02), = (0xB0), N (0x10)
	h1 := []byte("chr1 [LN=5]")
	h1Off := uint64(buf.Len())
	_ = binary.Write(&buf, binary.LittleEndian, uint32(len(h1)))
	buf.Write(h1)
	seq1 := []byte{0x00, 0x85, 0x02, 0xB0, 0x10}
	_ = binary.Write(&buf, binary.LittleEndian, uint64(len(seq1)))
	s1Off := uint64(buf.Len())
	buf.Write(seq1)

	// Contig 2: chr1_2 -> V (0x2C = T/-)
	h2 := []byte("chr1_2 [LN=1] [anchor=chr1:2]")
	h2Off := uint64(buf.Len())
	_ = binary.Write(&buf, binary.LittleEndian, uint32(len(h2)))
	buf.Write(h2)
	seq2 := []byte{0x2C}
	_ = binary.Write(&buf, binary.LittleEndian, uint64(len(seq2)))
	s2Off := uint64(buf.Len())
	buf.Write(seq2)

	// End sentinel
	_ = binary.Write(&buf, binary.LittleEndian, uint32(0))
	// Footer
	footerStart := uint64(buf.Len())
	_ = binary.Write(&buf, binary.LittleEndian, uint32(2))
	for _, entry := range []struct {
		name string
		h, s uint64
		l    uint64
	}{
		{"chr1", h1Off, s1Off, uint64(len(seq1))},
		{"chr1_2", h2Off, s2Off, uint64(len(seq2))},
	} {
		_ = binary.Write(&buf, binary.LittleEndian, uint16(len(entry.name)))
		buf.WriteString(entry.name)
		_ = binary.Write(&buf, binary.LittleEndian, entry.h)
		_ = binary.Write(&buf, binary.LittleEndian, entry.s)
		_ = binary.Write(&buf, binary.LittleEndian, entry.l)
	}
	_ = binary.Write(&buf, binary.LittleEndian, footerStart)
	buf.WriteString("BFAI")

	if err := os.WriteFile(bfaPath, buf.Bytes(), 0o600); err != nil {
		t.Fatal(err)
	}
	df, _ := os.Open(bfaPath)
	defer df.Close()
	st, _ := df.Stat()

	got, err := ReadCfastaSlice(df, st.Size(), nil, nil, "sample.bfa", "chr1", 0, 5)
	if err != nil {
		t.Fatalf("ReadCfastaSlice bfa: %v", err)
	}
	if got.Symbols != "AcR=N" {
		t.Fatalf("unexpected bfa symbols: %q", got.Symbols)
	}
	if len(got.Insertions) != 1 || got.Insertions[0].Pos != 2 || got.Insertions[0].A1 != "T" || got.Insertions[0].A2 != "" {
		t.Fatalf("unexpected bfa insertions: %+v", got.Insertions)
	}
	t.Run("short sequence", func(t *testing.T) {
		data := bytes.Clone(buf.Bytes())
		offset := footerStart + 4 + 2 + uint64(len("chr1")) + 8
		binary.LittleEndian.PutUint64(data[offset:], uint64(len(data)-1))
		got, err := ReadCfastaSlice(cfastaTestFile(t, data), int64(len(data)), nil, nil, "sample.bfa", "chr1", 0, 5)
		if err == nil || got != nil {
			t.Fatalf("short BFA sequence returned a successful window: %+v", got)
		}
	})
	t.Run("missing insertion", func(t *testing.T) {
		data := bytes.Clone(buf.Bytes())
		// The last footer entry ends with the insertion offset and length before the 12-byte trailer.
		binary.LittleEndian.PutUint64(data[len(data)-12-16:], uint64(len(data)))
		got, err := ReadCfastaSlice(cfastaTestFile(t, data), int64(len(data)), nil, nil, "sample.bfa", "chr1", 0, 5)
		if err == nil || got != nil {
			t.Fatalf("missing BFA insertion returned a successful slice: %+v", got)
		}
	})
}

func itoa(n int) string {
	return string(bytes.TrimSpace([]byte(
		func() string {
			b := make([]byte, 0, 12)
			if n == 0 {
				return "0"
			}
			for n > 0 {
				b = append([]byte{byte('0' + n%10)}, b...)
				n /= 10
			}
			return string(b)
		}(),
	)))
}
