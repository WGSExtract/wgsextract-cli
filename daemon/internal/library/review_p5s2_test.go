package library

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
)

func TestCheckPathsNotLabProtectedProtectsRegistryLabHardlinkAlias(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX hard-link alias check")
	}
	base, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	root := filepath.Join(base, "genomes")
	stateDir := filepath.Join(base, "state")
	if err := os.MkdirAll(root, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(stateDir, 0o755); err != nil {
		t.Fatal(err)
	}

	orig := filepath.Join(root, "orig.bam")
	alias := filepath.Join(root, "alias.bam")
	if err := os.WriteFile(orig, []byte("bam-payload"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Link(orig, alias); err != nil {
		t.Fatalf("os.Link: %v", err)
	}

	// Mark ONLY orig.bam as lab in library.json (no genome-config.toml overlay!).
	regPath := filepath.Join(stateDir, "library.json")
	regBody, err := json.Marshal(map[string]any{
		"schema":   "wgsextract.library-registry/1",
		"revision": "rev-1",
		"origins": map[string]string{
			PathID(orig): string(OriginLab),
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(regPath, regBody, 0o644); err != nil {
		t.Fatal(err)
	}

	svc := NewService(Options{
		AllowedRoots:     []string{root},
		RegistryPath:     regPath,
		AllowDestructive: true,
	})

	// Both the marked spelling AND its hard-link alias MUST be refused with 403 lab_file_protected.
	for _, target := range []string{orig, alias} {
		perr := svc.CheckPathsNotLabProtected(context.Background(), []string{target})
		ae, ok := AsAPIError(perr)
		if !ok || ae.Status != 403 || ae.Code != "lab_file_protected" {
			t.Fatalf("CheckPathsNotLabProtected(%s) = %v, want 403 lab_file_protected", filepath.Base(target), perr)
		}
	}
}

type endlessHeaderLineReader struct {
	prefix     byte
	started    bool
	bytesRead  atomic.Int64
	maxEmitted int64
}

func (r *endlessHeaderLineReader) Read(p []byte) (int, error) {
	rem := r.maxEmitted - r.bytesRead.Load()
	if rem <= 0 {
		return 0, io.EOF
	}
	n := len(p)
	if int64(n) > rem {
		n = int(rem)
	}
	for i := 0; i < n; i++ {
		if !r.started && i == 0 {
			p[i] = r.prefix
			r.started = true
		} else {
			p[i] = 'A'
		}
	}
	r.bytesRead.Add(int64(n))
	return n, nil
}

func TestVCFHeaderAndOrderProbeBoundAllocationBeforeReadingLongLine(t *testing.T) {
	t.Parallel()
	// 1. readVCFHeaderLines must stop at the budget without reading a 64 MiB unterminated line.
	const testLimit int64 = 256 << 10 // 256 KiB
	longReader := &endlessHeaderLineReader{prefix: '#', maxEmitted: 64 << 20}
	_, hitLimit, err := readVCFHeaderLines(longReader, testLimit)
	if err != nil {
		t.Fatalf("readVCFHeaderLines error: %v", err)
	}
	if !hitLimit {
		t.Fatalf("expected hitLimit=true for unterminated long header line")
	}
	if got := longReader.bytesRead.Load(); got > testLimit+64<<10 {
		t.Fatalf("readVCFHeaderLines read %d bytes, want <= %d", got, testLimit+64<<10)
	}

	// 2. Non-'#' huge data line stops immediately via Peek(1) without reading the line.
	nonHeader := &endlessHeaderLineReader{prefix: '1', maxEmitted: 64 << 20}
	hdr, hitLimit, err := readVCFHeaderLines(nonHeader, testLimit)
	if err != nil || hitLimit || hdr != "" {
		t.Fatalf("non-header probe: hdr=%q hitLimit=%v err=%v", hdr, hitLimit, err)
	}
	if got := nonHeader.bytesRead.Load(); got > 64<<10 {
		t.Fatalf("non-header probe read %d bytes, want <= 64 KiB", got)
	}

	// 3. checkVCFOrderFromHandle must bound an unterminated > 16 MiB decompressed line
	//    and return "" (stop cleanly at budget, NOT invalidVCFPosMsg or OOM).
	tmp := t.TempDir()
	gzPath := filepath.Join(tmp, "long_unterminated.vcf.gz")
	var gzBuf bytes.Buffer
	gzw, err := gzip.NewWriterLevel(&gzBuf, gzip.BestSpeed)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = gzw.Write([]byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))
	_, _ = gzw.Write([]byte("chr1\t100\t.\tA\tG\t.\tPASS\tINFO="))
	if err := gzw.Close(); err != nil {
		t.Fatal(err)
	}
	// Assemble a 20 MiB single unterminated data line via RFC 1952 multistream concatenation
	// (compresses tiny in gzip, > 16 MiB decompressed) without compressing 20 MiB at level 6.
	const aChunkSize = 64 << 10
	const aChunkCount = (20 << 20) / aChunkSize
	var aMemberBuf bytes.Buffer
	gzA, err := gzip.NewWriterLevel(&aMemberBuf, gzip.BestSpeed)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := gzA.Write(bytes.Repeat([]byte("A"), aChunkSize)); err != nil {
		t.Fatal(err)
	}
	if err := gzA.Close(); err != nil {
		t.Fatal(err)
	}
	aMember := aMemberBuf.Bytes()
	for i := 0; i < aChunkCount; i++ {
		gzBuf.Write(aMember)
	}
	if err := os.WriteFile(gzPath, gzBuf.Bytes(), 0o644); err != nil {
		t.Fatal(err)
	}
	f, err := os.Open(gzPath)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		t.Fatal(err)
	}
	msg, online := checkVCFOrderHandle(f, st.Size(), true)
	if online || msg != "" {
		t.Fatalf("checkVCFOrderFromHandle on >16 MiB line: msg=%q online=%v, want empty", msg, online)
	}
}

func TestVariantVerdictsCacheDoesNotRecallOnlineOnlyOrFollowSymlink(t *testing.T) {
	t.Parallel()
	base, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	stateDir := filepath.Join(base, "state")
	outsideDir := filepath.Join(base, "outside")
	if err := os.MkdirAll(stateDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(outsideDir, 0o755); err != nil {
		t.Fatal(err)
	}

	verdictPath := filepath.Join(stateDir, "library-variant-facts.json")
	payload := `{"abc":["variant_truncated","cut off"]}`
	if err := os.WriteFile(verdictPath, []byte(payload), 0o644); err != nil {
		t.Fatal(err)
	}

	// 1. Online-only verdict cache MUST yield empty/pending snapshot without opening.
	hookCalls := 0
	snap := readVariantVerdictsFile(context.Background(), verdictPath, func(_ context.Context, p string) (bool, error) {
		hookCalls++
		if p == verdictPath {
			return true, nil
		}
		return false, nil
	})
	if hookCalls != 1 || len(snap.Verdicts) != 0 {
		t.Fatalf("online-only verdict cache: hookCalls=%d verdicts=%v, want 1 and empty", hookCalls, snap.Verdicts)
	}

	// 2. Hook error fails closed (pending verdict, no open).
	snapErr := readVariantVerdictsFile(context.Background(), verdictPath, func(_ context.Context, _ string) (bool, error) {
		return false, errors.New("probe failed")
	})
	if len(snapErr.Verdicts) != 0 {
		t.Fatalf("hook-error verdict cache must return empty snapshot, got %v", snapErr.Verdicts)
	}

	// 3. Symlinked verdict cache is refused without following.
	if runtime.GOOS != "windows" {
		outsideVerdict := filepath.Join(outsideDir, "secret-verdicts.json")
		if err := os.WriteFile(outsideVerdict, []byte(payload), 0o644); err != nil {
			t.Fatal(err)
		}
		linked := filepath.Join(stateDir, "linked-verdicts.json")
		if err := os.Symlink(outsideVerdict, linked); err != nil {
			t.Fatal(err)
		}
		snapLink := readVariantVerdictsFile(context.Background(), linked, nil)
		if len(snapLink.Verdicts) != 0 || snapLink.Stamp != nil {
			t.Fatalf("symlinked verdict cache must be refused, got %+v", snapLink)
		}
	}

	// 4. Local non-online-only regular verdict cache loads cleanly.
	snapOK := readVariantVerdictsFile(context.Background(), verdictPath, func(_ context.Context, _ string) (bool, error) {
		return false, nil
	})
	if v, ok := snapOK.Verdicts["abc"]; !ok || v.Code != "variant_truncated" {
		t.Fatalf("valid local verdict cache failed to load: %+v", snapOK)
	}
	_ = strings.TrimSpace
}
