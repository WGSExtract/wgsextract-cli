package main

import (
	"bytes"
	"encoding/hex"
	"os"
	"path/filepath"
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
