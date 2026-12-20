package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"math/rand/v2"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func fasta(t testing.TB, data string) string {
	t.Helper()
	p := filepath.Join(t.TempDir(), "ref.fa")
	if err := os.WriteFile(p, []byte(data), 0600); err != nil {
		t.Fatal(err)
	}
	return p
}

func testRef(t testing.TB, data string, index bool) *reference {
	t.Helper()
	r, err := openReference(fasta(t, data), index)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { r.file.Close() })
	return r
}

func TestReferenceIdentity(t *testing.T) {
	a := testRef(t, ">a first\nACGT\nC\n>b\nGT\n", false)
	b := testRef(t, ">a\r\nAC\r\nGT\r\nC\r\n>b\r\nGT", false)
	if hex.EncodeToString(a.id[:]) != "dd0ce7041d76fc5b25186e487f851ef55593f0e77da74387ee3b6650144362e2" {
		t.Fatal("canonical reference digest changed")
	}
	if a.id != b.id {
		t.Fatal("identity changed with wrapping")
	}
	for _, s := range []string{">x\nACGTC\n>b\nGT", ">a\nACGTc\n>b\nGT", ">b\nGT\n>a\nACGTC", ">a\nACGT\n>b\nCGT"} {
		if a.id == testRef(t, s, false).id {
			t.Fatal("wrong reference accepted")
		}
	}
	buf := make([]byte, 4)
	if err := b.copyAt(buf, 1); err != nil || string(buf) != "CGTC" {
		t.Fatalf("%s: %v", buf, err)
	}
	if b.copyAt(buf, 2) != errCoordinate {
		t.Fatal("crossed contig boundary")
	}
}

// Names can each be nearly maxLine long and there can be 2^20 contigs, so
// verification must not hold every name until the identity is assembled.
func TestReferenceNamesBoundedMemory(t *testing.T) {
	defer runtime.GOMAXPROCS(runtime.GOMAXPROCS(2))
	const contigs, nameLength = 128, 512 << 10
	path := filepath.Join(t.TempDir(), "names.fa")
	f, err := os.Create(path)
	if err != nil {
		t.Fatal(err)
	}
	w := bufio.NewWriter(f)
	name := bytes.Repeat([]byte("n"), nameLength)
	for i := range contigs {
		name[0] = byte('a' + i%26)
		name[1] = byte('a' + i/26)
		w.WriteString(">")
		w.Write(name)
		w.WriteString(" description\nACGT\n")
	}
	if err := errors.Join(w.Flush(), f.Close()); err != nil {
		t.Fatal(err)
	}
	var before, after runtime.MemStats
	runtime.ReadMemStats(&before)
	r, err := openReference(path, false)
	runtime.ReadMemStats(&after)
	if err != nil {
		t.Fatal(err)
	}
	defer r.file.Close()
	// The line buffer and one read buffer per worker are fixed; names are
	// contigs*nameLength = 64 MiB.
	if alloc := after.TotalAlloc - before.TotalAlloc; alloc > maxLine+16<<20 {
		t.Fatalf("allocated %d MiB to verify %d MiB of names", alloc>>20, contigs*nameLength>>20)
	}
	// The identity still hashes each full name, recomputed here directly.
	want := sha256.New()
	want.Write([]byte("WGFQ2-FASTA\x01"))
	bases := sha256.Sum256([]byte("ACGT"))
	for i := range contigs {
		name[0] = byte('a' + i%26)
		name[1] = byte('a' + i/26)
		want.Write(binary.LittleEndian.AppendUint32(nil, nameLength))
		want.Write(name)
		want.Write(binary.LittleEndian.AppendUint32(nil, 4))
		want.Write(bases[:])
	}
	if !bytes.Equal(want.Sum(nil), r.id[:]) {
		t.Fatal("identity changed")
	}
}

// Contig digests and blocks run on GOMAXPROCS workers. The reference ID
// and every archive byte must not depend on that count.
func TestDeterministicAcrossWorkers(t *testing.T) {
	rng := rand.New(rand.NewPCG(14, 3))
	var fa strings.Builder
	var mates [2]strings.Builder
	for c := range 40 {
		contig := make([]byte, 1500+37*c)
		for i := range contig {
			contig[i] = "ACGT"[rng.IntN(4)]
		}
		fmt.Fprintf(&fa, ">c%d desc\n", c)
		for i := 0; i < len(contig); i += 61 {
			fmt.Fprintf(&fa, "%s\n", contig[i:min(i+61, len(contig))])
		}
		for range 10 {
			start := rng.IntN(len(contig) - 400)
			r1 := bytes.Clone(contig[start : start+120])
			r2 := append(bytes.Clone(contig[start+250:start+300]), contig[start+303:start+373]...)
			reverseComplement(r2)
			r1[rng.IntN(120)] = 'N'
			for m, seq := range [][]byte{r1, r2} {
				fmt.Fprintf(&mates[m], "@c%d:%d/%d\n%s\n+\n%s\n", c, start, m+1, seq, strings.Repeat("F", len(seq)))
			}
		}
	}
	path := fasta(t, fa.String())
	// Blocks are encoded concurrently too: two blocks of short reads.
	var short strings.Builder
	for i := range maxRecords + 7 {
		fmt.Fprintf(&short, "@s%d\n%s\n+\nI\n", i, "ACGT"[i%4:i%4+1])
	}
	defer runtime.GOMAXPROCS(runtime.GOMAXPROCS(0))
	var id [32]byte
	var want, wantBlocks []byte
	for _, procs := range []int{1, 2, 4} {
		runtime.GOMAXPROCS(procs)
		ref, err := openReference(path, true)
		if err != nil {
			t.Fatal(err)
		}
		data := archive(t, ref, mates[0].String(), mates[1].String())
		ref.file.Close()
		blocks := archive(t, nil, short.String())
		if want == nil {
			id, want, wantBlocks = ref.id, data, blocks
			continue
		}
		if ref.id != id || !bytes.Equal(data, want) || !bytes.Equal(blocks, wantBlocks) {
			t.Fatalf("GOMAXPROCS=%d: reference ID %x, %d and %d archive bytes; want %x, %d and %d", procs, ref.id, len(data), len(blocks), id, len(want), len(wantBlocks))
		}
	}
	roundTrip(t, wantBlocks, nil, short.String())
	frame := want[len(magic)+2+32:]
	if b, _, _, err := parseBlock(frame[8:8+le.Uint32(frame)], 2, testRef(t, fa.String(), false), nCols); err != nil || b.opts&mappedBases == 0 || b.cols[shifts].size == 0 {
		t.Fatalf("fixture missed mapped or gapped reads: %v", err)
	}
}

// Cached span reads must return exactly what a direct read returns,
// including near and past the end of the file.
func TestSpanCacheMatchesReadAt(t *testing.T) {
	rng := rand.New(rand.NewPCG(8, 8))
	data := make([]byte, 20000)
	for i := range data {
		data[i] = byte(rng.IntN(256))
	}
	f, err := os.Open(fasta(t, string(data)))
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	c := spanCache{file: f}
	for i := range 5000 {
		b := make([]byte, 1+rng.IntN(3000))
		off := int64(rng.IntN(len(data) + 100))
		if i%3 == 0 {
			off = int64(len(data) - rng.IntN(len(b)+50))
		}
		want := make([]byte, len(b))
		wantN, wantErr := f.ReadAt(want, off)
		n, err := c.ReadAt(b, off)
		if (err == nil) != (wantErr == nil) || err == nil && (n != wantN || !bytes.Equal(b, want)) {
			t.Fatalf("read %d at %d: %d %v, want %d %v", len(b), off, n, err, wantN, wantErr)
		}
	}
}

func TestPredict(t *testing.T) {
	seq := []byte("TAGGCGGGAACGGAGTAACCACGAACGCATTGCATTCCATCAGGTGGCTGTTAGCTTA")
	r := testRef(t, ">a\n"+string(seq), true)
	for _, rev := range []bool{false, true} {
		if rev {
			reverseComplement(seq)
		}
		dst := make([]byte, len(seq))
		p, err := r.predict(seq, dst)
		if err != nil || p != (prediction{position: 1, reverse: rev}) || !bytes.Equal(dst, seq) {
			t.Fatalf("prediction %+v: %v", p, err)
		}
	}
}
