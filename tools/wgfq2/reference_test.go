package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

func fasta(t *testing.T, data string) string {
	t.Helper()
	p := filepath.Join(t.TempDir(), "ref.fa")
	if err := os.WriteFile(p, []byte(data), 0600); err != nil {
		t.Fatal(err)
	}
	return p
}

func testRef(t *testing.T, data string, index bool) *reference {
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
