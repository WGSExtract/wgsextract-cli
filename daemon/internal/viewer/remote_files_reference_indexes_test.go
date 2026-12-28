package viewer

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func TestLocalViewerClosesParentOnPolicyRestoreError(t *testing.T) {
	dir := realViewerTempDir(t)
	parent, err := os.Stat(dir)
	if err != nil {
		t.Fatal(err)
	}
	// Darwin /dev/fd stat reports the descriptor filesystem's device number.
	// Stat a duplicated directory handle to compare the underlying identity.
	directoryInfo := func(path string) (os.FileInfo, error) {
		f, err := os.Open(path)
		if err != nil {
			return nil, err
		}
		defer f.Close()
		return f.Stat()
	}
	restoreErr := errors.New("policy restore failed")
	var path string
	defer dataless.SetThreadPolicyHookForTest(func(_ int32, fn func() error) error {
		if err := fn(); err != nil {
			return err
		}
		fds, err := os.ReadDir("/dev/fd")
		if err != nil {
			t.Skip("descriptor inspection unavailable")
		}
		for _, fd := range fds {
			candidate := filepath.Join("/dev/fd", fd.Name())
			if info, err := os.Stat(candidate); err != nil || !info.IsDir() {
				continue
			}
			if info, err := directoryInfo(candidate); err == nil && os.SameFile(parent, info) {
				path = candidate
				break
			}
		}
		return restoreErr
	})()
	_, err = openLocalViewerFile(context.Background(), filepath.Join(dir, "sample"), func(p string) (string, error) { return p, nil }, false, false, nil)
	if !errors.Is(err, restoreErr) || path == "" {
		t.Fatalf("expected restore error after opening parent, got %v, fd=%q", err, path)
	}
	if info, err := directoryInfo(path); err == nil && os.SameFile(parent, info) {
		t.Fatal("parent descriptor left open after restore failure")
	}
}

func TestRemoteForgetPreservesCommittedReplacement(t *testing.T) {
	cfg := filepath.Join(t.TempDir(), "remote.toml")
	rc := NewRemoteConnection(cfg)
	rc.opMu.Lock()
	done := make(chan *auth.HTTPError, 1)
	go func() { done <- rc.Forget() }()
	deadline := time.Now().Add(5 * time.Second)
	for {
		rc.stateMu.Lock()
		revoked := rc.loaded
		rc.stateMu.Unlock()
		if revoked {
			break
		}
		if time.Now().After(deadline) {
			rc.opMu.Unlock()
			t.Fatal("Forget did not revoke the connection immediately")
		}
		runtime.Gosched()
	}
	// Finish a replacement while Forget is still waiting for the disk lock.
	gen, herr := rc.BeginImport("replacement")
	if herr != nil {
		rc.opMu.Unlock()
		t.Fatal(herr)
	}
	addr := remoteConfigTOML{URL: "https://replacement.example.test/v1", Token: strings.Repeat("a", 32)}
	imported, herr := rc.persistImportedAddressLocked(addr, gen)
	rc.FinishImport("replacement")
	rc.opMu.Unlock()
	if err := <-done; err != nil || herr != nil {
		t.Fatalf("Forget: %v, replacement import: %v", err, herr)
	}
	reloaded, err := NewRemoteConnection(cfg).Status()
	if err != nil || reloaded.Destination != imported.Destination {
		t.Fatalf("replacement lost after restart: got %q (%v), want %q", reloaded.Destination, err, imported.Destination)
	}
}

// P1 #2: Forget propagates non-ENOENT removal errors while still revoking in-memory state immediately.
func TestRemoteConnection_ForgetPropagatesNonENOENTAndRevokesInMemory(t *testing.T) {
	dir := t.TempDir()
	cfgPath := filepath.Join(dir, "remote.toml")
	srcPath := filepath.Join(dir, "source.toml")
	token := "remote-bearer-token-0123456789abcdef0123456789"
	if err := os.WriteFile(srcPath, []byte(fmt.Sprintf("url = \"http://127.0.0.1:9999/v1\"\ntoken = %q\n", token)), 0o600); err != nil {
		t.Fatal(err)
	}

	rc := NewRemoteConnection(cfgPath)
	gen, herr := rc.BeginImport("imp-1")
	if herr != nil {
		t.Fatalf("BeginImport: %v", herr)
	}
	st, herr := rc.Import(srcPath, gen)
	rc.FinishImport("imp-1")
	if herr != nil || st.ID == "" {
		t.Fatalf("Import: st=%+v err=%v", st, herr)
	}

	// Replace cfgPath with a non-empty directory so os.Remove fails with a non-ENOENT error on all OSes.
	if err := os.Remove(cfgPath); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(cfgPath, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(cfgPath, "keep"), []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}

	ferr := rc.Forget()
	if ferr == nil || ferr.Status != http.StatusInternalServerError {
		t.Fatalf("Forget on unremovable config: got %v, want 500 error", ferr)
	}
	// In-memory revocation must still have taken effect immediately.
	if _, rerr := rc.Require(st.ID); rerr == nil {
		t.Fatalf("Require(%q) succeeded after failed Forget; expected immediate in-memory revocation", st.ID)
	}
	afterStatus, serr := rc.Status()
	if serr != nil || afterStatus.ID != "" || afterStatus.Destination != "" {
		t.Fatalf("Status after Forget: got %+v err=%v, want empty", afterStatus, serr)
	}

	// Once removed, Forget on an already-absent file (ENOENT) must succeed.
	if err := os.RemoveAll(cfgPath); err != nil {
		t.Fatal(err)
	}
	if ferr := rc.Forget(); ferr != nil {
		t.Fatalf("Forget on absent file: got %v, want nil", ferr)
	}
}

// P1 #3: A pending remote open cannot publish a grant if RevokeAll ran before lock acquisition
// (even if the replacement import was subsequently cancelled leaving the old connection active).
func TestRemoteViewer_RevokeAllInvalidatesPendingOpenBeforePublish(t *testing.T) {
	remoteToken := "remote-bearer-token-0123456789abcdef0123456789"
	files := map[string][]byte{
		"/srv/sample.bam":     []byte("0123456789"),
		"/srv/sample.bam.bai": []byte("idx"),
		"/srv/ref.fa":         []byte(">chr1\nACGT\n"),
		"/srv/ref.fa.fai":     []byte("chr1\t4\t6\t4\t5\n"),
	}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+remoteToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		data, ok := files[r.URL.Query().Get("path")]
		if !ok {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		w.Header().Set("ETag", `"v1"`)
		w.Header().Set("Content-Range", fmt.Sprintf("bytes 0-0/%d", len(data)))
		w.Header().Set("Content-Length", "1")
		w.WriteHeader(http.StatusPartialContent)
	}))
	defer upstream.Close()

	dir := t.TempDir()
	cfgPath := filepath.Join(dir, "remote.toml")
	srcPath := filepath.Join(dir, "src.toml")
	if err := os.WriteFile(srcPath, []byte(fmt.Sprintf("url = %q\ntoken = %q\n", upstream.URL+"/v1", remoteToken)), 0o600); err != nil {
		t.Fatal(err)
	}
	rc := NewRemoteConnection(cfgPath)
	gen, herr := rc.BeginImport("init")
	if herr != nil {
		t.Fatal(herr)
	}
	connStatus, herr := rc.Import(srcPath, gen)
	rc.FinishImport("init")
	if herr != nil {
		t.Fatal(herr)
	}

	rv := NewRemoteViewer(rc)
	defer rv.Close()

	reachedPublish := make(chan struct{})
	allowPublish := make(chan struct{})
	rv.beforePublishHook = func() {
		close(reachedPublish)
		<-allowPublish
	}

	type openOutcome struct {
		sess *Session
		err  *auth.HTTPError
	}
	done := make(chan openOutcome, 1)
	go func() {
		s, e := rv.Open(
			context.Background(),
			"pending-open-owner",
			connStatus.ID,
			"/srv/sample.bam",
			"/srv/sample.bam.bai",
			"/srv/ref.fa",
			"chr1:1-4",
			true,
		)
		done <- openOutcome{sess: s, err: e}
	}()

	select {
	case <-reachedPublish:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for open to reach publish boundary")
	}

	// Simulate a replacement import that starts (calling RevokeAll) and is then cancelled,
	// leaving the original connection active.
	_, berr := rv.BeginImport("cancelled-replacement")
	if berr != nil {
		t.Fatalf("BeginImport replacement: %v", berr)
	}
	rv.Connection.CancelImport("cancelled-replacement")
	rv.Connection.FinishImport("cancelled-replacement")

	close(allowPublish)
	out := <-done
	if out.sess != nil || out.err == nil || out.err.Status != http.StatusUnauthorized || out.err.Message != "remoteGrantExpired" {
		t.Fatalf("expected 401 remoteGrantExpired after RevokeAll, got sess=%+v err=%v", out.sess, out.err)
	}

	rv.mu.Lock()
	remaining := len(rv.grants)
	rv.mu.Unlock()
	if remaining != 0 {
		t.Fatalf("expected 0 grants published after RevokeAll, got %d", remaining)
	}
}

// P1 #4: FileStore.Serve refuses post-grant evicted unapproved files, wraps unapproved opens & reads
// in dataless.WithoutRecall, and carries exact-file approvals into the grant.
func TestFileStore_ServeEnforcesOnlineOnlyAndNoRecallPolicy(t *testing.T) {
	lib := t.TempDir()
	unapprovedFile := filepath.Join(lib, "unapproved.fa")
	approvedFile := filepath.Join(lib, "approved.fa")
	payload := bytes.Repeat([]byte("ACGT"), 20_000) // > 64 KiB so Serve streams multiple chunks
	if err := os.WriteFile(unapprovedFile, payload, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(approvedFile, payload, 0o600); err != nil {
		t.Fatal(err)
	}

	var evicted atomic.Bool
	checkOnline := func(_ context.Context, p string) (bool, error) {
		if !evicted.Load() {
			return false, nil
		}
		return filepath.Base(p) == "unapproved.fa" || filepath.Base(p) == "approved.fa", nil
	}

	store := NewFileStore(nil)
	grant, err := store.GrantWithOptions(context.Background(), GrantOptions{
		ReferenceFiles:     []string{unapprovedFile, approvedFile},
		Roots:              []string{lib},
		RootKey:            "k1",
		ApprovedOnlineOnly: []string{approvedFile},
		CheckOnlineOnly:    checkOnline,
	})
	if err != nil {
		t.Fatalf("GrantWithOptions: %v", err)
	}
	token := grant.Headers[strings.ToLower(TokenHeader)]

	// 1. Verify thread-policy hook observes WithoutRecall (Off) for unapproved open AND chunk reads.
	var mu sync.Mutex
	var observedPolicies []int32
	restoreHook := dataless.SetThreadPolicyHookForTest(func(policy int32, fn func() error) error {
		mu.Lock()
		observedPolicies = append(observedPolicies, policy)
		mu.Unlock()
		return fn()
	})
	defer restoreHook()

	{
		req := httptest.NewRequest(http.MethodGet, grant.URLs[unapprovedFile], nil)
		req.Header.Set(TokenHeader, token)
		rec := httptest.NewRecorder()
		if herr := store.Serve(rec, req, grant.URLs[unapprovedFile], []string{lib}, "k1"); herr != nil {
			t.Fatalf("Serve hydrated unapproved: %v", herr)
		}
		if rec.Code != http.StatusOK || !bytes.Equal(rec.Body.Bytes(), payload) {
			t.Fatalf("Serve hydrated unapproved: status=%d len=%d", rec.Code, rec.Body.Len())
		}
		mu.Lock()
		offCount := 0
		onCount := 0
		for _, p := range observedPolicies {
			if p == dataless.IOPolMaterializeDatalessFilesOff {
				offCount++
			}
			if p == dataless.IOPolMaterializeDatalessFilesOn {
				onCount++
			}
		}
		observedPolicies = nil
		mu.Unlock()
		if offCount < 3 || onCount != 0 {
			t.Fatalf("unapproved Serve must use WithoutRecall on open and every chunk read: off=%d on=%d", offCount, onCount)
		}
	}

	// 2. Evict BOTH files after grant creation (inode, size, and mtime are unchanged!).
	evicted.Store(true)

	// Unapproved file MUST be refused with 409 file_online_only!
	{
		req := httptest.NewRequest(http.MethodGet, grant.URLs[unapprovedFile], nil)
		req.Header.Set(TokenHeader, token)
		rec := httptest.NewRecorder()
		herr := store.Serve(rec, req, grant.URLs[unapprovedFile], []string{lib}, "k1")
		if herr == nil || herr.Status != http.StatusConflict || herr.Code != "file_online_only" {
			t.Fatalf("evicted unapproved file: got %+v, want 409 file_online_only", herr)
		}
	}

	// Exact-file approved file MUST still serve using WithMaterialization!
	{
		mu.Lock()
		observedPolicies = nil
		mu.Unlock()
		req := httptest.NewRequest(http.MethodGet, grant.URLs[approvedFile], nil)
		req.Header.Set(TokenHeader, token)
		rec := httptest.NewRecorder()
		if herr := store.Serve(rec, req, grant.URLs[approvedFile], []string{lib}, "k1"); herr != nil {
			t.Fatalf("evicted exact-approved file should serve: %v", herr)
		}
		if rec.Code != http.StatusOK || !bytes.Equal(rec.Body.Bytes(), payload) {
			t.Fatalf("approved Serve mismatch: status=%d len=%d", rec.Code, rec.Body.Len())
		}
		mu.Lock()
		onCount := 0
		for _, p := range observedPolicies {
			if p == dataless.IOPolMaterializeDatalessFilesOn {
				onCount++
			}
		}
		mu.Unlock()
		if onCount < 2 {
			t.Fatalf("approved Serve must use WithMaterialization for open and reads: on=%d", onCount)
		}
	}
}

// P1 #5: Reference-directory identity is pinned at Grant and RsidIndex discovery time;
// replacing the root directory even with a hardlink to the exact same leaf inode must fail closed.
// Supported in-root symlink aliases remain usable via single resolution + verified handles.
func TestReferenceDirectoryIdentityPinnedAndInRootAliasPreserved(t *testing.T) {
	parent := t.TempDir()
	refDir := filepath.Join(parent, "reference")
	if err := os.MkdirAll(filepath.Join(refDir, "real"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(refDir, "downloads"), 0o755); err != nil {
		t.Fatal(err)
	}
	fasta := filepath.Join(refDir, "ref.fa")
	if err := os.WriteFile(fasta, []byte(">chr1\nACGT\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(fasta+".fai", []byte("chr1\t248956422\t6\t4\t5\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	// 1. Grant reference file, then replace refDir with a different directory inode containing a hardlink to the same file inode.
	store := NewFileStore(nil)
	grant, err := store.Grant([]string{fasta}, []string{refDir}, "key1", nil, nil, nil)
	if err != nil {
		t.Fatalf("Grant: %v", err)
	}
	token := grant.Headers[strings.ToLower(TokenHeader)]

	oldRefDir := filepath.Join(parent, "reference-old")
	if err := os.Rename(refDir, oldRefDir); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(refDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Link(filepath.Join(oldRefDir, "ref.fa"), fasta); err != nil {
		t.Fatalf("hardlink: %v", err)
	}

	req := httptest.NewRequest(http.MethodGet, grant.URLs[fasta], nil)
	req.Header.Set(TokenHeader, token)
	rec := httptest.NewRecorder()
	herr := store.Serve(rec, req, grant.URLs[fasta], []string{refDir}, "key1")
	if herr == nil || herr.Status != http.StatusForbidden {
		t.Fatalf("Serve after reference root directory swap: got %+v, want 403", herr)
	}

	// Restore original refDir for in-root alias test.
	_ = os.RemoveAll(refDir)
	if err := os.Rename(oldRefDir, refDir); err != nil {
		t.Fatal(err)
	}

	// 2. Supported in-root symlink alias for an annotation VCF + TBI is discovered and resolved once.
	if runtime.GOOS != "windows" {
		realVCF := filepath.Join(refDir, "real", "clinvar_hg38.vcf.gz")
		realTBI := realVCF + ".tbi"
		bgzf := minimalBGZF(t, "##fileformat=VCFv4.2\nchr1\t100\t.\tA\tG\t.\tPASS\t.\n")
		tbi := minimalTabix(t, []string{"chr1"}, TabixPresetVCF)
		if err := os.WriteFile(realVCF, bgzf, 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(realTBI, tbi, 0o600); err != nil {
			t.Fatal(err)
		}
		aliasVCF := filepath.Join(refDir, "downloads", "clinvar_hg38.vcf.gz")
		aliasTBI := aliasVCF + ".tbi"
		if err := os.Symlink(realVCF, aliasVCF); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(realTBI, aliasTBI); err != nil {
			t.Fatal(err)
		}
		tracks, aerr := InstalledAnnotations(context.Background(), fasta, refDir, nil)
		if aerr != nil {
			t.Fatalf("InstalledAnnotations: %v", aerr)
		}
		if len(tracks) != 1 || tracks[0].Name != "ClinVar" {
			t.Fatalf("expected in-root alias ClinVar track, got %+v", tracks)
		}
		canonRealVCF, _ := filepath.EvalSymlinks(realVCF)
		if tracks[0].URL != canonRealVCF {
			t.Fatalf("expected resolved canonical in-root URL %q, got %q", canonRealVCF, tracks[0].URL)
		}
	}
}

// P1 #6: Same-size replacement with preserved mtime and ErrFileBusy map to 409 Conflict.
func TestFileStore_SameSizeChangeAndBusyErrorMapTo409(t *testing.T) {
	mapped := mapViewerOpenError(confined.ErrFileBusy, "/tmp/sample.bam")
	var herr *auth.HTTPError
	if !errors.As(mapped, &herr) || herr.Status != http.StatusConflict || herr.Code != "file_changed" {
		t.Fatalf("ErrFileBusy mapping: got %+v, want 409 file_changed", mapped)
	}

	lib := t.TempDir()
	f := filepath.Join(lib, "sample.bam")
	if err := os.WriteFile(f, []byte("aaaa1111"), 0o600); err != nil {
		t.Fatal(err)
	}
	origInfo, err := os.Stat(f)
	if err != nil {
		t.Fatal(err)
	}
	origMtime := origInfo.ModTime()

	store := NewFileStore(nil)
	grant, err := store.Grant([]string{f}, []string{lib}, "k1", nil, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	token := grant.Headers[strings.ToLower(TokenHeader)]

	// Overwrite with identical byte length and explicitly restore the original mtime.
	if err := os.WriteFile(f, []byte("bbbb2222"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(f, origMtime, origMtime); err != nil {
		t.Fatal(err)
	}

	req := httptest.NewRequest(http.MethodGet, grant.URLs[f], nil)
	req.Header.Set(TokenHeader, token)
	rec := httptest.NewRecorder()
	serveErr := store.Serve(rec, req, grant.URLs[f], []string{lib}, "k1")
	if serveErr == nil || serveErr.Status != http.StatusConflict {
		t.Fatalf("same-size/same-mtime overwrite must fail with 409, got %+v", serveErr)
	}
}

// P1 #7: Streaming FAI parser bounds total size and line length and preserves whitespace/blank-line semantics.
func TestReferenceMetadata_StreamingBounds(t *testing.T) {
	dir := t.TempDir()

	// Oversized single line (> 64 KiB) must be rejected cleanly.
	longLineFA := filepath.Join(dir, "longline.fa")
	longContig := strings.Repeat("A", maxFAILineBytes+128)
	if err := os.WriteFile(longLineFA+".fai", []byte(longContig+"\t100\t0\t50\t51\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := ReferenceMetadata(longLineFA); err == nil {
		t.Fatalf("expected error for oversized .fai line")
	}

	// Internal blank line returns (nil, nil), matching prior ReferenceMetadata semantics.
	blankFA := filepath.Join(dir, "blank.fa")
	if err := os.WriteFile(blankFA+".fai", []byte("chr1\t248956422\t0\t50\t51\n\nchr2\t1000\t0\t50\t51\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	meta, err := ReferenceMetadata(blankFA)
	if err != nil || meta != nil {
		t.Fatalf("internal blank line: got meta=%+v err=%v, want nil, nil", meta, err)
	}

	// Leading/trailing blank lines and CRLF are accepted cleanly.
	validFA := filepath.Join(dir, "valid.fa")
	if err := os.WriteFile(validFA+".fai", []byte("\r\nchr1\t248956422\t0\t50\t51\r\nchr2\t1000\t0\t50\t51\r\n\r\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	meta, err = ReferenceMetadata(validFA)
	if err != nil || meta == nil || meta.Build != "hg38" || meta.Reference["chr2"] != 1000 {
		t.Fatalf("valid CRLF .fai: got meta=%+v err=%v", meta, err)
	}
}

// P1 #8: Tabix validates reference count before touching names and rejects NUL-filled / duplicate / excess names
// without huge allocations.
func TestTabixContigs_RejectsNulFloodAndExcessNamesWithoutLargeAlloc(t *testing.T) {
	dir := t.TempDir()

	writeGZ := func(name string, raw []byte) string {
		p := filepath.Join(dir, name)
		var buf bytes.Buffer
		zw, err := gzip.NewWriterLevel(&buf, gzip.BestSpeed)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := zw.Write(raw); err != nil {
			t.Fatal(err)
		}
		if err := zw.Close(); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, buf.Bytes(), 0o600); err != nil {
			t.Fatal(err)
		}
		return p
	}

	// Pre-compress a single 64 KiB NUL gzip member once so 4 MiB NUL-flood fixtures
	// assemble in microseconds via RFC 1952 multistream concatenation.
	const nulChunkSize = 64 << 10
	const nulFloodChunks = (4 << 20) / nulChunkSize
	var nulMemberBuf bytes.Buffer
	zwNul, err := gzip.NewWriterLevel(&nulMemberBuf, gzip.BestSpeed)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := zwNul.Write(make([]byte, nulChunkSize)); err != nil {
		t.Fatal(err)
	}
	if err := zwNul.Close(); err != nil {
		t.Fatal(err)
	}
	nulMember := nulMemberBuf.Bytes()

	buildTBIHeader := func(declaredRefs uint32, namesLen uint32) []byte {
		hdr := make([]byte, 36)
		copy(hdr[0:4], "TBI\x01")
		binary.LittleEndian.PutUint32(hdr[4:8], declaredRefs)
		binary.LittleEndian.PutUint32(hdr[8:12], 65536) // BED preset
		binary.LittleEndian.PutUint32(hdr[12:16], 1)
		binary.LittleEndian.PutUint32(hdr[16:20], 2)
		binary.LittleEndian.PutUint32(hdr[20:24], 3)
		binary.LittleEndian.PutUint32(hdr[24:28], uint32('#'))
		binary.LittleEndian.PutUint32(hdr[28:32], 0)
		binary.LittleEndian.PutUint32(hdr[32:36], namesLen)
		return hdr
	}

	writeNulFloodTBI := func(name string, declaredRefs uint32, trailingBody int) string {
		p := filepath.Join(dir, name)
		var buf bytes.Buffer
		zw, err := gzip.NewWriterLevel(&buf, gzip.BestSpeed)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := zw.Write(buildTBIHeader(declaredRefs, 4<<20)); err != nil {
			t.Fatal(err)
		}
		if err := zw.Close(); err != nil {
			t.Fatal(err)
		}
		for i := 0; i < nulFloodChunks; i++ {
			buf.Write(nulMember)
		}
		if trailingBody > 0 {
			zwTail, err := gzip.NewWriterLevel(&buf, gzip.BestSpeed)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := zwTail.Write(make([]byte, trailingBody)); err != nil {
				t.Fatal(err)
			}
			if err := zwTail.Close(); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.WriteFile(p, buf.Bytes(), 0o600); err != nil {
			t.Fatal(err)
		}
		return p
	}

	buildTBI := func(declaredRefs uint32, namesBuf []byte, trailingBody int) []byte {
		hdr := buildTBIHeader(declaredRefs, uint32(len(namesBuf)))
		raw := make([]byte, 0, len(hdr)+len(namesBuf)+trailingBody)
		raw = append(raw, hdr...)
		raw = append(raw, namesBuf...)
		raw = append(raw, make([]byte, trailingBody)...)
		return raw
	}

	// Case 1: 4 MiB of NUL bytes in names with declaredRefs = 2_000_000 (far larger than remaining bytes).
	pExceeds := writeNulFloodTBI("exceeds.tbi", 2_000_000, 8)
	runtime.GC()
	var before, after runtime.MemStats
	runtime.ReadMemStats(&before)
	if _, err := TabixContigs(pExceeds, 1024, TabixPresetBed); err == nil {
		t.Fatalf("expected error for declared references exceeding remaining bytes")
	}
	runtime.ReadMemStats(&after)
	// Total allocations should be close to the 4 MiB inflate buffer, nowhere near hundreds of MiB.
	if after.TotalAlloc-before.TotalAlloc > 48<<20 {
		t.Fatalf("unexpectedly large allocation rejecting NUL flood: %d bytes", after.TotalAlloc-before.TotalAlloc)
	}

	// Case 2: 4 MiB of NUL bytes with declaredRefs = 1 (first entry is empty).
	pEmpty := writeNulFloodTBI("empty.tbi", 1, 8)
	runtime.GC()
	runtime.ReadMemStats(&before)
	if _, err := TabixContigs(pEmpty, 1024, TabixPresetBed); err == nil {
		t.Fatalf("expected error for empty first tabix name")
	}
	runtime.ReadMemStats(&after)
	if after.TotalAlloc-before.TotalAlloc > 48<<20 {
		t.Fatalf("unexpectedly large allocation rejecting empty name: %d bytes", after.TotalAlloc-before.TotalAlloc)
	}

	// Case 3: Excess names (2 names present, declaredRefs = 1).
	pExcess := writeGZ("excess.tbi", buildTBI(1, []byte("chr1\x00chr2\x00"), 8))
	if _, err := TabixContigs(pExcess, 1024, TabixPresetBed); err == nil {
		t.Fatalf("expected error for excess tabix names")
	}

	// Case 4: Duplicate names.
	pDup := writeGZ("dup.tbi", buildTBI(2, []byte("chr1\x00chr1\x00"), 16))
	if _, err := TabixContigs(pDup, 1024, TabixPresetBed); err == nil {
		t.Fatalf("expected error for duplicate tabix names")
	}
}

// P1 #9: SQLite enforces shared page+byte budget across B-tree and overflow pages,
// bounds record header column counts and decoded fields, and retains only needed metadata.
func TestSQLite_SharedBudgetAndBoundedRecordDecoding(t *testing.T) {
	// 1. Record header declaring > maxSQLiteRecordCols NULL columns must fail immediately.
	hdrLen := 1000
	var payload []byte
	// Varint for hdrLen+2 (2-byte varint for 1002: 0x87 0x6a)
	totalHdr := hdrLen + 2
	payload = append(payload, byte(0x80|(totalHdr>>7)), byte(totalHdr&0x7f))
	payload = append(payload, make([]byte, hdrLen)...) // 1000 NULL serial types
	if _, err := decodeSQLiteRecord(payload, 4); err == nil {
		t.Fatalf("expected column limit error for 1000-column record header")
	}

	// 2. Valid record with 5 columns decoded with maxCols=2 returns ONLY 2 columns without decoding trailing columns.
	rec := []byte{
		6,  // header size = 6 bytes (1 size + 5 serial types)
		8,  // col 0: int 0
		9,  // col 1: int 1
		15, // col 2: 1-byte text "X"
		15, // col 3: 1-byte text "Y"
		15, // col 4: 1-byte text "Z"
		'X', 'Y', 'Z',
	}
	cols, err := decodeSQLiteRecord(rec, 2)
	if err != nil {
		t.Fatalf("decodeSQLiteRecord(maxCols=2): %v", err)
	}
	if len(cols) != 2 || cols[0].i != 0 || cols[1].i != 1 {
		t.Fatalf("unexpected decoded cols: %+v", cols)
	}

	// 3. Overflow pages and extracted payload bytes must charge the shared sqliteBudget.
	// Build a minimal 512-byte-page SQLite DB with page 1 (table leaf) containing one cell
	// whose payload overflows across pages 2 -> 3 -> 4 -> 5.
	const pageSize = 512
	const numPages = 6
	dbBytes := make([]byte, pageSize*numPages)
	copy(dbBytes[0:16], sqliteHeaderMagic)
	binary.BigEndian.PutUint16(dbBytes[16:18], pageSize)
	dbBytes[18] = 1
	dbBytes[19] = 1
	binary.BigEndian.PutUint32(dbBytes[28:32], numPages)

	// Page 1 B-tree header starts at offset 100: leaf table (0x0d), 1 cell.
	p1 := dbBytes[0:pageSize]
	p1[100] = 0x0d
	binary.BigEndian.PutUint16(p1[103:105], 1)
	cellOff := 200
	binary.BigEndian.PutUint16(p1[105:107], uint16(cellOff))
	binary.BigEndian.PutUint16(p1[108:110], uint16(cellOff))

	// Payload size = 2000 bytes (2-byte varint: 0x8f 0x50), rowid = 1.
	// For u=512: maxLocal=477, minLocal=40, k = 40 + ((2000-40)%508) = 40 + 436 = 476 <= 477 -> localSize=476?
	// Wait: cellOff=200 only leaves 312 bytes, so use payloadSize=1600 -> k = 40 + ((1600-40)%508) = 40 + 36 = 76!
	// localSize = 76 fits easily at cellOff=200 (200+3+76+4=283 < 512)!
	// Remaining = 1524 bytes -> ceil(1524/508) = 3 overflow pages (pages 2, 3, 4).
	p1[cellOff] = 0x8c // varint 1600: (0x0c<<7)|0x40 = 1536+64 = 1600
	p1[cellOff+1] = 0x40
	p1[cellOff+2] = 0x01 // rowid = 1
	// Record header inside local payload: hdrSize=3, col0=int 0 (8), col1=text of len 1597 (st = 1597*2+13 = 3207 -> 2-byte varint)
	// Actually we just need extractPayload to read pages 2 -> 3 -> 4.
	// Set local payload bytes at cellOff+3 .. cellOff+3+76, then nextPage=2 at cellOff+3+76.
	p1[cellOff+3] = 4 // hdrSize=4
	p1[cellOff+4] = 8 // col0 = 0
	// st = 1596*2 + 13 = 3205 -> 0x99 0x05 ((0x19<<7)|0x05 = 3200+5)
	p1[cellOff+5] = 0x99
	p1[cellOff+6] = 0x05
	binary.BigEndian.PutUint32(p1[cellOff+3+76:cellOff+3+80], 2)
	// Overflow chain: page 2 -> 3 -> 4 -> 0
	binary.BigEndian.PutUint32(dbBytes[1*pageSize:1*pageSize+4], 3)
	binary.BigEndian.PutUint32(dbBytes[2*pageSize:2*pageSize+4], 4)
	binary.BigEndian.PutUint32(dbBytes[3*pageSize:3*pageSize+4], 0)

	dbPath := filepath.Join(realViewerTempDir(t), "overflow.sqlite")
	if err := os.WriteFile(dbPath, dbBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	db, err := openSQLiteReadOnly(dbPath)
	if err != nil {
		t.Fatalf("openSQLiteReadOnly: %v", err)
	}
	defer db.Close()

	// With maxPages=3, visiting 1 B-tree page + 3 overflow pages = 4 pages MUST exceed budget!
	tightPageBudget := &sqliteBudget{maxPages: 3, maxBytes: maxSQLiteBudgetBytes}
	err = db.scanBTree(1, 0, tightPageBudget, 2, func(sqliteRow) (bool, error) { return true, nil })
	if err == nil || !strings.Contains(err.Error(), "page budget") {
		t.Fatalf("expected overflow pages to trip shared page budget, got err=%v pages=%d", err, tightPageBudget.pages)
	}

	// With maxBytes=1024, extracting a 1600-byte payload MUST exceed byte budget!
	tightByteBudget := &sqliteBudget{maxPages: 100, maxBytes: 1024}
	err = db.scanBTree(1, 0, tightByteBudget, 2, func(sqliteRow) (bool, error) { return true, nil })
	if err == nil || !strings.Contains(err.Error(), "byte budget") {
		t.Fatalf("expected payload bytes to trip shared byte budget, got err=%v bytes=%d", err, tightByteBudget.bytes)
	}

	// With sufficient budget, the scan succeeds and charges all 4 pages (1 leaf + 3 overflow) and 1600 bytes.
	fullBudget := &sqliteBudget{maxPages: 10, maxBytes: 4096}
	rowsSeen := 0
	err = db.scanBTree(1, 0, fullBudget, 2, func(r sqliteRow) (bool, error) {
		rowsSeen++
		return true, nil
	})
	if err != nil || rowsSeen != 1 || fullBudget.pages != 4 || fullBudget.bytes != 1600 {
		t.Fatalf("full scan: err=%v rows=%d pages=%d bytes=%d (want nil, 1, 4, 1600)", err, rowsSeen, fullBudget.pages, fullBudget.bytes)
	}
}

// P1 #5 & #9: LookupRsid pins reference-directory identity (failing closed if root directory is swapped
// even with a hardlink to the same SQLite inode), and validation rejects oversized chrom names while
// ignoring arbitrary extra metadata keys.
func TestRsidIndex_RootIdentityPinnedAndValidationBounds(t *testing.T) {
	parent := realViewerTempDir(t)
	refDir := filepath.Join(parent, "ref")
	if err := os.MkdirAll(filepath.Join(refDir, "downloads"), 0o755); err != nil {
		t.Fatal(err)
	}
	fasta := filepath.Join(refDir, "ref.fa")
	if err := os.WriteFile(fasta, []byte(">chr1\nACGT\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(fasta+".fai", []byte("chr1\t248956422\t6\t4\t5\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	dbPath := filepath.Join(refDir, "downloads", "dbsnp_common_hg38.rsid.sqlite")
	buildTestRsidSQLite(t, dbPath, "hg38", [][3]string{{"42", "chr1", "500"}}, false)

	status, idx, err := InstalledRsidIndex(context.Background(), fasta, refDir, nil)
	if err != nil || !status.Available || idx == nil {
		t.Fatalf("InstalledRsidIndex: status=%+v idx=%+v err=%v", status, idx, err)
	}
	okRes := LookupRsid(idx, "rs42", []string{refDir})
	if okRes.Problem != "" || okRes.Locus == "" {
		t.Fatalf("LookupRsid before root swap: got %+v", okRes)
	}

	// Swap refDir with a brand-new directory inode and hardlink the exact same SQLite inode into it.
	oldRefDir := filepath.Join(parent, "ref-old")
	if err := os.Rename(refDir, oldRefDir); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(refDir, "downloads"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Link(filepath.Join(oldRefDir, "downloads", "dbsnp_common_hg38.rsid.sqlite"), dbPath); err != nil {
		t.Fatalf("hardlink sqlite: %v", err)
	}

	swappedRes := LookupRsid(idx, "rs42", []string{refDir})
	if swappedRes.Problem != "rsidIndexInvalid" {
		t.Fatalf("LookupRsid after reference root swap: got %+v, want rsidIndexInvalid", swappedRes)
	}

	// Oversized chrom name (> maxSQLiteChromNameLen) must fail validation.
	badDB := filepath.Join(parent, "bad_chrom.sqlite")
	buildTestRsidSQLite(t, badDB, "hg38", [][3]string{{"42", strings.Repeat("c", maxSQLiteChromNameLen+10), "500"}}, false)
	if isValidRsidDatabase(badDB, "hg38") {
		t.Fatalf("expected SQLite DB with oversized chrom name to fail validation")
	}
}
