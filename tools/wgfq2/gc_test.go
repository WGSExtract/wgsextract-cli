package main

import (
	"os"
	"path/filepath"
	"runtime/debug"
	"testing"
)

func gcPercent() int {
	p := debug.SetGCPercent(100)
	debug.SetGCPercent(p)
	return p
}

// GOGC is process wide: the 100 default, a custom percentage and a disabled
// collector.
var gcSettings = []int{100, 200, 7, -1}

func withGCPercent(t *testing.T, percent int) {
	t.Helper()
	previous := debug.SetGCPercent(percent)
	t.Cleanup(func() { debug.SetGCPercent(previous) })
}

// Opening a reference, as tests and other codec callers do, must leave the
// collector setting alone, whether the open succeeds or fails.
func TestOpenReferenceKeepsGCPercent(t *testing.T) {
	good, bad := fasta(t, ">a\nACGTACGT\n"), fasta(t, ">a\nACGT\n\n")
	for _, percent := range gcSettings {
		withGCPercent(t, percent)
		for _, index := range []bool{true, false} {
			r, err := openReference(good, index)
			if err != nil {
				t.Fatal(err)
			}
			r.file.Close()
			if got := gcPercent(); got != percent {
				t.Fatalf("GOGC %d after a successful open, want %d", got, percent)
			}
			if _, err := openReference(bad, index); err == nil {
				t.Fatal("accepted an empty line")
			}
			if got := gcPercent(); got != percent {
				t.Fatalf("GOGC %d after a failed open, want %d", got, percent)
			}
		}
	}
}

// The encode command paces collections only for its own lifetime and
// restores the previous setting on success and on failure.
func TestEncodeCommandRestoresGCPercent(t *testing.T) {
	dir := t.TempDir()
	p := func(name string) string { return filepath.Join(dir, name) }
	ref := fasta(t, ">chr1\nACTGACTGGT\n")
	for name, data := range map[string]string{"good.fq": left, "bad.fq": "@x\nT\n+\n"} {
		if err := os.WriteFile(p(name), []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	for i, percent := range gcSettings {
		withGCPercent(t, percent)
		arc := p("arc" + string(rune('a'+i)))
		if err := run([]string{"encode", arc, p("good.fq")}, ref); err != nil {
			t.Fatal(err)
		}
		if got := gcPercent(); got != percent {
			t.Fatalf("GOGC %d after an encode, want %d", got, percent)
		}
		if err := run([]string{"encode", arc + "-bad", p("bad.fq")}, ref); err == nil {
			t.Fatal("accepted malformed FASTQ")
		}
		if got := gcPercent(); got != percent {
			t.Fatalf("GOGC %d after a failed encode, want %d", got, percent)
		}
	}
}

func TestPaceCollections(t *testing.T) {
	for _, tc := range []struct{ previous, during int }{{100, 12}, {200, 12}, {7, 7}, {-1, -1}} {
		withGCPercent(t, tc.previous)
		restore := paceCollections(2 << 30)
		if got := gcPercent(); got != tc.during {
			t.Fatalf("GOGC %d while encoding from %d, want %d", got, tc.previous, tc.during)
		}
		restore()
		if got := gcPercent(); got != tc.previous {
			t.Fatalf("GOGC %d after encoding, want %d", got, tc.previous)
		}
	}
}
