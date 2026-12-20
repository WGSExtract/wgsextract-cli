package main

import (
	"bytes"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const left = "@dup/1 note\r\nAcgTnNRY\n+opaque\r\nF:#,F:#,\r\n@dup/1\n\r\n+\n\n@dup/1\nN\r\n+one\n#"
const right = "@dup/2 other\nN\n+\n,\n@dup/2\ntg\r\n+dup/2\r\nFa\n@dup/2\r\nTT\n+\nFA\r\n"

func archive(t testing.TB, ref *reference, inputs ...string) []byte {
	t.Helper()
	var src []io.Reader
	for _, s := range inputs {
		src = append(src, strings.NewReader(s))
	}
	var buf bytes.Buffer
	if err := encode(src, &buf, ref); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func decode(src io.Reader, dst []io.Writer, ref *reference) error {
	columns, err := readHeader(src, len(dst), ref)
	if err != nil {
		return err
	}
	return restoreBlocks(src, dst, ref, columns)
}

func roundTrip(t *testing.T, data []byte, ref *reference, want ...string) {
	t.Helper()
	out := make([]bytes.Buffer, len(want))
	var dst []io.Writer
	for i := range out {
		dst = append(dst, &out[i])
	}
	if err := decode(bytes.NewReader(data), dst, ref); err != nil {
		t.Fatal(err)
	}
	for i, w := range want {
		if out[i].String() != w {
			t.Fatalf("mate %d bytes differ", i+1)
		}
	}
}

func TestExact(t *testing.T) {
	roundTrip(t, archive(t, nil, left, right), nil, left, right)
	roundTrip(t, archive(t, nil, left), nil, left)
	roundTrip(t, archive(t, nil, ""), nil, "")
}

func TestWrongReference(t *testing.T) {
	ref := testRef(t, ">chr1\nACTG", true)
	data := archive(t, ref, left, right)
	for _, r := range []*reference{nil, testRef(t, ">chr1\nACGG", false)} {
		var out bytes.Buffer
		if err := decode(bytes.NewReader(data), []io.Writer{&out, &out}, r); !errors.Is(err, wrongReference) || out.Len() != 0 {
			t.Fatalf("err %v; wrote %d", err, out.Len())
		}
	}
	roundTrip(t, data, testRef(t, ">chr1 description\r\nAC\r\nTG\r\n", false), left, right)
}

func TestStaging(t *testing.T) {
	dir := t.TempDir()
	p := func(name string) string { return filepath.Join(dir, name) }
	data := archive(t, nil, left, right)
	data[len(data)-1] ^= 1
	if err := os.WriteFile(p("arc"), data, 0600); err != nil {
		t.Fatal(err)
	}
	if err := run([]string{"decode", p("arc"), p("one"), p("two")}, ""); err == nil {
		t.Fatal("accepted wrong digest")
	}
	entries, err := os.ReadDir(dir)
	if err != nil || len(entries) != 1 {
		t.Fatal("published partial output")
	}
}

func TestPublicationRollback(t *testing.T) {
	path := filepath.Join(t.TempDir(), "mate")
	if err := stage([]string{path, path}, func(w []io.Writer) error { return nil }); err == nil {
		t.Fatal("accepted same output twice")
	}
	if _, err := os.Lstat(path); !os.IsNotExist(err) {
		t.Fatal("partial output after second link failed")
	}
	if err := os.WriteFile(path, []byte("original"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := stage([]string{path}, func(w []io.Writer) error { return nil }); err == nil {
		t.Fatal("accepted existing output")
	}
	if b, err := os.ReadFile(path); err != nil || string(b) != "original" {
		t.Fatal("existing output changed")
	}
}
