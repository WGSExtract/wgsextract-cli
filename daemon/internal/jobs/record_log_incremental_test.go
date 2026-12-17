package jobs

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestIncrementalLogSplitUTF8CRLFAndPartialLine(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	root, err := openConfinedJobsRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()

	const name = "split.log"
	fullPath := filepath.Join(dir, name)

	// 1. Split partial line without trailing newline: "hel" then "lo\n" must NOT inject a synthetic '\n'.
	if err := os.WriteFile(fullPath, []byte("hel"), 0o600); err != nil {
		t.Fatal(err)
	}
	var chunk1 bytes.Buffer
	var meta1 LogStreamMeta
	if err := StreamJobLogPreviewInRoot(root, name, 200, 262144, true, func(m LogStreamMeta) { meta1 = m }, &chunk1); err != nil {
		t.Fatalf("preview 1: %v", err)
	}
	if chunk1.String() != "hel" || meta1.End != 3 || meta1.Generation == "" {
		t.Fatalf("preview 1 got (%q, end=%d, gen=%q), want (%q, end=3)", chunk1.String(), meta1.End, meta1.Generation, "hel")
	}

	// Append "lo\n" + first byte of 'é' (0xC3) while job is active.
	f, err := os.OpenFile(fullPath, os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.Write([]byte{'l', 'o', '\n', 'c', 'a', 'f', 0xC3}); err != nil {
		f.Close()
		t.Fatal(err)
	}
	f.Close()

	var chunk2 bytes.Buffer
	var meta2 LogStreamMeta
	if err := StreamJobLogRangeInRoot(root, name, meta1.End, 200, 262144, true, meta1.Generation, func(m LogStreamMeta) { meta2 = m }, &chunk2); err != nil {
		t.Fatalf("range 2: %v", err)
	}
	// Must hold back trailing 0xC3 so End=9 (not 10) and no U+FFFD is emitted.
	if meta2.Reset || chunk2.String() != "lo\ncaf" || meta2.End != 9 || meta2.Size != 10 {
		t.Fatalf("range 2 got (reset=%v, %q, end=%d, size=%d), want (false, %q, end=9, size=10)", meta2.Reset, chunk2.String(), meta2.End, meta2.Size, "lo\ncaf")
	}

	// Polling again while 0xC3 is still incomplete must keep End=9 (no bytes emitted, cursor does NOT skip 0xC3).
	var chunkHold bytes.Buffer
	var metaHold LogStreamMeta
	if err := StreamJobLogRangeInRoot(root, name, meta2.End, 200, 262144, true, meta2.Generation, func(m LogStreamMeta) { metaHold = m }, &chunkHold); err != nil {
		t.Fatalf("range hold: %v", err)
	}
	if metaHold.Reset || chunkHold.Len() != 0 || metaHold.End != 9 || metaHold.Size != 10 {
		t.Fatalf("range hold got (reset=%v, %q, end=%d, size=%d), want empty at end=9", metaHold.Reset, chunkHold.String(), metaHold.End, metaHold.Size)
	}

	// Append second byte of 'é' (0xA9) + first 3 bytes of 4-byte emoji '😀' (F0 9F 98).
	f, err = os.OpenFile(fullPath, os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.Write([]byte{0xA9, ' ', 0xF0, 0x9F, 0x98}); err != nil {
		f.Close()
		t.Fatal(err)
	}
	f.Close()

	var chunk3 bytes.Buffer
	var meta3 LogStreamMeta
	if err := StreamJobLogRangeInRoot(root, name, meta2.End, 200, 262144, true, meta2.Generation, func(m LogStreamMeta) { meta3 = m }, &chunk3); err != nil {
		t.Fatalf("range 3: %v", err)
	}
	if meta3.Reset || chunk3.String() != "é " || meta3.End != 12 || meta3.Size != 15 {
		t.Fatalf("range 3 got (reset=%v, %q, end=%d, size=%d), want (false, %q, end=12, size=15)", meta3.Reset, chunk3.String(), meta3.End, meta3.Size, "é ")
	}

	// Append final byte of '😀' (0x80) + "line1\r" (split CRLF).
	f, err = os.OpenFile(fullPath, os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.Write([]byte{0x80, '\n', 'r', '1', '\r'}); err != nil {
		f.Close()
		t.Fatal(err)
	}
	f.Close()

	var chunk4 bytes.Buffer
	var meta4 LogStreamMeta
	if err := StreamJobLogRangeInRoot(root, name, meta3.End, 200, 262144, true, meta3.Generation, func(m LogStreamMeta) { meta4 = m }, &chunk4); err != nil {
		t.Fatalf("range 4: %v", err)
	}
	// Trailing lone '\r' must be held back while active!
	if meta4.Reset || chunk4.String() != "😀\nr1" || meta4.End != 19 || meta4.Size != 20 {
		t.Fatalf("range 4 got (reset=%v, %q, end=%d, size=%d), want (false, %q, end=19, size=20)", meta4.Reset, chunk4.String(), meta4.End, meta4.Size, "😀\nr1")
	}

	// Append "\nr2\r" (completes CRLF, leaves another trailing '\r').
	f, err = os.OpenFile(fullPath, os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.Write([]byte("\nr2\r")); err != nil {
		f.Close()
		t.Fatal(err)
	}
	f.Close()

	var chunk5 bytes.Buffer
	var meta5 LogStreamMeta
	if err := StreamJobLogRangeInRoot(root, name, meta4.End, 200, 262144, true, meta4.Generation, func(m LogStreamMeta) { meta5 = m }, &chunk5); err != nil {
		t.Fatalf("range 5: %v", err)
	}
	if meta5.Reset || chunk5.String() != "\nr2" || meta5.End != 23 || meta5.Size != 24 {
		t.Fatalf("range 5 got (reset=%v, %q, end=%d, size=%d), want (false, %q, end=23, size=24)", meta5.Reset, chunk5.String(), meta5.End, meta5.Size, "\nr2")
	}

	// Job finishes (active=false): held-back trailing lone '\r' flushes as '\n'.
	var chunk6 bytes.Buffer
	var meta6 LogStreamMeta
	if err := StreamJobLogRangeInRoot(root, name, meta5.End, 200, 262144, false, meta5.Generation, func(m LogStreamMeta) { meta6 = m }, &chunk6); err != nil {
		t.Fatalf("range 6: %v", err)
	}
	if meta6.Reset || chunk6.String() != "\n" || meta6.End != 24 {
		t.Fatalf("range 6 got (reset=%v, %q, end=%d), want (false, %q, end=24)", meta6.Reset, chunk6.String(), meta6.End, "\n")
	}

	combined := chunk1.String() + chunk2.String() + chunk3.String() + chunk4.String() + chunk5.String() + chunk6.String()
	want := "hello\ncafé 😀\nr1\nr2\n"
	if combined != want {
		t.Fatalf("combined incremental log = %q, want %q", combined, want)
	}
}

func TestIncrementalLogRotationDetectsEqualAndLargerReplacements(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	root, err := openConfinedJobsRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()

	const name = "rotate.log"
	fullPath := filepath.Join(dir, name)
	if err := os.WriteFile(fullPath, []byte("old-log-1\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	var initial bytes.Buffer
	var meta1 LogStreamMeta
	if err := StreamJobLogPreviewInRoot(root, name, 200, 262144, false, func(m LogStreamMeta) { meta1 = m }, &initial); err != nil {
		t.Fatalf("initial preview: %v", err)
	}
	if initial.String() != "old-log-1\n" || meta1.End != 10 || meta1.Generation == "" {
		t.Fatalf("unexpected initial preview: %q %+v", initial.String(), meta1)
	}

	// 1. Atomic rename replacement with EQUAL size (10 bytes).
	tmpEqual := filepath.Join(dir, "rotate.equal.tmp")
	if err := os.WriteFile(tmpEqual, []byte("new-log-2\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(tmpEqual, fullPath); err != nil {
		t.Fatal(err)
	}
	var equalBuf bytes.Buffer
	var metaEqual LogStreamMeta
	if err := StreamJobLogRangeInRoot(root, name, meta1.End, 200, 262144, false, meta1.Generation, func(m LogStreamMeta) { metaEqual = m }, &equalBuf); err != nil {
		t.Fatalf("equal rotation: %v", err)
	}
	if !metaEqual.Reset || equalBuf.String() != "new-log-2\n" || metaEqual.Generation == meta1.Generation {
		t.Fatalf("equal rename rotation got (reset=%v, %q, gen=%q vs old=%q)", metaEqual.Reset, equalBuf.String(), metaEqual.Generation, meta1.Generation)
	}

	// 2. Atomic rename replacement with LARGER size (24 bytes > previous offset 10).
	tmpLarger := filepath.Join(dir, "rotate.larger.tmp")
	if err := os.WriteFile(tmpLarger, []byte("brand new larger log!!!\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(tmpLarger, fullPath); err != nil {
		t.Fatal(err)
	}
	var largerBuf bytes.Buffer
	var metaLarger LogStreamMeta
	if err := StreamJobLogRangeInRoot(root, name, metaEqual.End, 200, 262144, false, metaEqual.Generation, func(m LogStreamMeta) { metaLarger = m }, &largerBuf); err != nil {
		t.Fatalf("larger rotation: %v", err)
	}
	if !metaLarger.Reset || largerBuf.String() != "brand new larger log!!!\n" || metaLarger.Generation == metaEqual.Generation {
		t.Fatalf("larger rename rotation got (reset=%v, %q, gen=%q vs old=%q)", metaLarger.Reset, largerBuf.String(), metaLarger.Generation, metaEqual.Generation)
	}

	// 3. In-place O_TRUNC overwrite (same inode!) with LARGER content -> prefix hash mismatch still resets cleanly.
	if err := os.WriteFile(fullPath, []byte("in-place overwritten even larger content\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	var inplaceBuf bytes.Buffer
	var metaInplace LogStreamMeta
	if err := StreamJobLogRangeInRoot(root, name, metaLarger.End, 200, 262144, false, metaLarger.Generation, func(m LogStreamMeta) { metaInplace = m }, &inplaceBuf); err != nil {
		t.Fatalf("in-place rotation: %v", err)
	}
	if !metaInplace.Reset || inplaceBuf.String() != "in-place overwritten even larger content\n" || metaInplace.Generation == metaLarger.Generation {
		t.Fatalf("in-place rotation got (reset=%v, %q, gen=%q vs old=%q)", metaInplace.Reset, inplaceBuf.String(), metaInplace.Generation, metaLarger.Generation)
	}
}

func TestIncrementalLogSameInodeSamePrefixOverwriteAndAppend(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	root, err := openConfinedJobsRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()

	statIno := func(path string) uint64 {
		t.Helper()
		f, err := os.Open(path)
		if err != nil {
			t.Fatal(err)
		}
		defer f.Close()
		meta, err := confined.FileHandleMeta(f)
		if err != nil {
			t.Fatal(err)
		}
		return meta.Ino
	}

	cases := []struct {
		name   string
		prefix string
	}{
		{name: "short_prefix", prefix: "header\n"},
		{name: "full_256B_prefix", prefix: strings.Repeat("H", int(logGenerationAnchorBytes)) + "\n"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fileName := tc.name + ".log"
			fullPath := filepath.Join(dir, fileName)

			initialContent := tc.prefix + "old\n"
			if err := os.WriteFile(fullPath, []byte(initialContent), 0o600); err != nil {
				t.Fatal(err)
			}
			origIno := statIno(fullPath)

			// Initial preview.
			var buf1 bytes.Buffer
			var meta1 LogStreamMeta
			if err := StreamJobLogPreviewInRoot(root, fileName, 200, 262144, false, func(m LogStreamMeta) { meta1 = m }, &buf1); err != nil {
				t.Fatalf("initial preview: %v", err)
			}
			if buf1.String() != initialContent || meta1.End != int64(len(initialContent)) || meta1.Generation == "" {
				t.Fatalf("initial got (%q, %+v)", buf1.String(), meta1)
			}

			// Unchanged poll -> no reset, no delta, same generation.
			var unchangedBuf bytes.Buffer
			var metaUnchanged LogStreamMeta
			if err := StreamJobLogRangeInRoot(root, fileName, meta1.End, 200, 262144, false, meta1.Generation, func(m LogStreamMeta) { metaUnchanged = m }, &unchangedBuf); err != nil {
				t.Fatalf("unchanged range: %v", err)
			}
			if metaUnchanged.Reset || unchangedBuf.Len() != 0 || metaUnchanged.End != meta1.End || metaUnchanged.Generation != meta1.Generation {
				t.Fatalf("unchanged got (reset=%v, %q, %+v)", metaUnchanged.Reset, unchangedBuf.String(), metaUnchanged)
			}

			// 1. Same-inode, same-prefix, equal-size in-place overwrite ("...old\n" -> "...new\n").
			equalContent := tc.prefix + "new\n"
			if err := os.WriteFile(fullPath, []byte(equalContent), 0o600); err != nil {
				t.Fatal(err)
			}
			if gotIno := statIno(fullPath); gotIno != origIno {
				t.Fatalf("expected same inode on in-place equal overwrite: got %d want %d", gotIno, origIno)
			}
			var equalBuf bytes.Buffer
			var metaEqual LogStreamMeta
			if err := StreamJobLogRangeInRoot(root, fileName, meta1.End, 200, 262144, false, meta1.Generation, func(m LogStreamMeta) { metaEqual = m }, &equalBuf); err != nil {
				t.Fatalf("same-prefix equal overwrite: %v", err)
			}
			if !metaEqual.Reset || equalBuf.String() != equalContent || metaEqual.End != int64(len(equalContent)) || metaEqual.Generation == meta1.Generation {
				t.Fatalf("same-prefix equal overwrite got (reset=%v, %q, %+v), old gen=%q", metaEqual.Reset, equalBuf.String(), metaEqual, meta1.Generation)
			}

			// 2. Same-inode, same-prefix, larger in-place overwrite ("...new\n" -> "...new-longer-line\n").
			largerContent := tc.prefix + "new-longer-line\n"
			if err := os.WriteFile(fullPath, []byte(largerContent), 0o600); err != nil {
				t.Fatal(err)
			}
			if gotIno := statIno(fullPath); gotIno != origIno {
				t.Fatalf("expected same inode on in-place larger overwrite: got %d want %d", gotIno, origIno)
			}
			var largerBuf bytes.Buffer
			var metaLarger LogStreamMeta
			if err := StreamJobLogRangeInRoot(root, fileName, metaEqual.End, 200, 262144, false, metaEqual.Generation, func(m LogStreamMeta) { metaLarger = m }, &largerBuf); err != nil {
				t.Fatalf("same-prefix larger overwrite: %v", err)
			}
			if !metaLarger.Reset || largerBuf.String() != largerContent || metaLarger.End != int64(len(largerContent)) || metaLarger.Generation == metaEqual.Generation {
				t.Fatalf("same-prefix larger overwrite got (reset=%v, %q, %+v), old gen=%q", metaLarger.Reset, largerBuf.String(), metaLarger, metaEqual.Generation)
			}

			// 3. Normal append ("...new-longer-line\n" -> "...new-longer-line\nmore\n") returns incremental delta (Reset=false) with advanced generation.
			f, err := os.OpenFile(fullPath, os.O_WRONLY|os.O_APPEND, 0o600)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := f.WriteString("more\n"); err != nil {
				f.Close()
				t.Fatal(err)
			}
			f.Close()

			var appendBuf bytes.Buffer
			var metaAppend LogStreamMeta
			if err := StreamJobLogRangeInRoot(root, fileName, metaLarger.End, 200, 262144, false, metaLarger.Generation, func(m LogStreamMeta) { metaAppend = m }, &appendBuf); err != nil {
				t.Fatalf("normal append: %v", err)
			}
			wantEnd := int64(len(largerContent) + len("more\n"))
			if metaAppend.Reset || appendBuf.String() != "more\n" || metaAppend.Start != metaLarger.End || metaAppend.End != wantEnd || metaAppend.Generation == "" || metaAppend.Generation == metaLarger.Generation {
				t.Fatalf("normal append got (reset=%v, %q, %+v), prev gen=%q", metaAppend.Reset, appendBuf.String(), metaAppend, metaLarger.Generation)
			}

			// Subsequent unchanged poll with the advanced generation stays unchanged (no reset, no delta).
			var unchangedAfterAppend bytes.Buffer
			var metaAfter LogStreamMeta
			if err := StreamJobLogRangeInRoot(root, fileName, metaAppend.End, 200, 262144, false, metaAppend.Generation, func(m LogStreamMeta) { metaAfter = m }, &unchangedAfterAppend); err != nil {
				t.Fatalf("unchanged after append: %v", err)
			}
			if metaAfter.Reset || unchangedAfterAppend.Len() != 0 || metaAfter.End != wantEnd || metaAfter.Generation != metaAppend.Generation {
				t.Fatalf("unchanged after append got (reset=%v, %q, %+v)", metaAfter.Reset, unchangedAfterAppend.String(), metaAfter)
			}
		})
	}
}
