package server

import (
	"bytes"
	"context"
	"errors"
	"image"
	"image/jpeg"
	"image/png"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func encodeTestJPEG(t *testing.T, w, h int) []byte {
	t.Helper()
	img := image.NewRGBA(image.Rect(0, 0, w, h))
	wDen := max(1, w-1)
	hDen := max(1, h-1)
	for y := 0; y < h; y++ {
		row := img.Pix[y*img.Stride : y*img.Stride+w*4]
		g := uint8((y * 255) / hDen)
		for x := 0; x < w; x++ {
			off := x * 4
			row[off] = uint8((x * 255) / wDen)
			row[off+1] = g
			row[off+2] = uint8(((x ^ y) * 3) & 0xff)
			row[off+3] = 255
		}
	}
	var buf bytes.Buffer
	if err := jpeg.Encode(&buf, img, &jpeg.Options{Quality: 95}); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func encodeTestAlphaPNG(t *testing.T, w, h int) []byte {
	t.Helper()
	img := image.NewNRGBA(image.Rect(0, 0, w, h))
	halfH := h / 2
	for y := 0; y < h; y++ {
		row := img.Pix[y*img.Stride : y*img.Stride+w*4]
		alpha := uint8(255)
		if y < halfH {
			alpha = 120
		}
		for x := 0; x < w; x++ {
			off := x * 4
			row[off] = 30
			row[off+1] = 180
			row[off+2] = 90
			row[off+3] = alpha
		}
	}
	var buf bytes.Buffer
	if err := png.Encode(&buf, img); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func TestNativePersonPhotoSiblingTrailingSpaceHTTP(t *testing.T) {
	t.Parallel()
	if runtime.GOOS == "windows" {
		t.Skip("Windows strips trailing spaces from directory names")
	}
	base, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	root := filepath.Join(base, "genomes")
	stateDir := filepath.Join(base, "state")
	aliceNoSpace := filepath.Join(root, "Alice")
	aliceWithSpace := filepath.Join(root, "Alice ")
	for _, d := range []string{stateDir, aliceNoSpace, aliceWithSpace} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	vcf := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
	_ = os.WriteFile(filepath.Join(aliceNoSpace, "a.vcf"), vcf, 0o644)
	_ = os.WriteFile(filepath.Join(aliceWithSpace, "b.vcf"), vcf, 0o644)
	// Alice has an unreadable catalog (withheld remotely) and a private photo.
	_ = os.WriteFile(filepath.Join(aliceNoSpace, library.GenomeConfigFileName), []byte("bad = [toml"), 0o644)
	secretPhoto := encodeTestJPEG(t, 120, 80)
	_ = os.WriteFile(filepath.Join(aliceNoSpace, "person_photo.jpg"), secretPhoto, 0o600)

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(stateDir, "library.json"),
	})
	_, client, desktopBase, remoteBase, remoteCookie := setupP4S4ServerWithRemote(t, Config{
		NativeLibrary: libSvc,
	})

	idNoSpace := library.PathID(aliceNoSpace)
	idWithSpace := library.PathID(aliceWithSpace)

	// Remote GET for "Alice " MUST return 404 (never leak "Alice"'s photo).
	remReq, _ := http.NewRequest(http.MethodGet, remoteBase+"/api/next/people/"+idWithSpace+"/photo", nil)
	remReq.AddCookie(remoteCookie)
	remResp, err := client.Do(remReq)
	if err != nil {
		t.Fatal(err)
	}
	remResp.Body.Close()
	if remResp.StatusCode != http.StatusNotFound {
		t.Fatalf("remote GET Alice  photo expected 404, got %d", remResp.StatusCode)
	}

	// Desktop upload for "Alice " MUST write into "Alice /person_photo.png" and leave "Alice/person_photo.jpg" unchanged.
	spacePNG := encodeTestAlphaPNG(t, 80, 60)
	upReq, _ := http.NewRequest(http.MethodPost, desktopBase+"/v1/library/people/"+idWithSpace+"/photo", bytes.NewReader(spacePNG))
	upReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	upReq.Header.Set("Content-Type", "image/png")
	upResp, err := client.Do(upReq)
	if err != nil {
		t.Fatal(err)
	}
	upResp.Body.Close()
	if upResp.StatusCode != http.StatusOK {
		t.Fatalf("desktop POST Alice  photo expected 200, got %d", upResp.StatusCode)
	}
	gotAliceSecret, err := os.ReadFile(filepath.Join(aliceNoSpace, "person_photo.jpg"))
	if err != nil || !bytes.Equal(gotAliceSecret, secretPhoto) {
		t.Fatalf("upload to Alice  corrupted sibling Alice/person_photo.jpg: err=%v", err)
	}

	// Remote GET for "Alice " returns Alice 's PNG, while remote GET for "Alice" stays 404.
	remReq2, _ := http.NewRequest(http.MethodGet, remoteBase+"/api/next/people/"+idWithSpace+"/photo", nil)
	remReq2.AddCookie(remoteCookie)
	remResp2, err := client.Do(remReq2)
	if err != nil {
		t.Fatal(err)
	}
	remBody2, _ := io.ReadAll(remResp2.Body)
	remResp2.Body.Close()
	if remResp2.StatusCode != http.StatusOK || !bytes.Equal(remBody2, spacePNG) {
		t.Fatalf("remote GET Alice  photo expected 200 spacePNG, got %d len=%d", remResp2.StatusCode, len(remBody2))
	}
	remNoSpace, _ := http.NewRequest(http.MethodGet, remoteBase+"/api/next/people/"+idNoSpace+"/photo", nil)
	remNoSpace.AddCookie(remoteCookie)
	remNoSpaceResp, err := client.Do(remNoSpace)
	if err != nil {
		t.Fatal(err)
	}
	remNoSpaceResp.Body.Close()
	if remNoSpaceResp.StatusCode != http.StatusNotFound {
		t.Fatalf("remote GET Alice (unreadable catalog) expected 404, got %d", remNoSpaceResp.StatusCode)
	}

	// Desktop DELETE for "Alice " deletes only Alice /person_photo.png and leaves Alice/person_photo.jpg intact.
	delReq, _ := http.NewRequest(http.MethodDelete, desktopBase+"/v1/library/people/"+idWithSpace+"/photo", nil)
	delReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	delResp, err := client.Do(delReq)
	if err != nil {
		t.Fatal(err)
	}
	delResp.Body.Close()
	if delResp.StatusCode != http.StatusOK {
		t.Fatalf("desktop DELETE Alice  photo expected 200, got %d", delResp.StatusCode)
	}
	gotAliceAfterDel, err := os.ReadFile(filepath.Join(aliceNoSpace, "person_photo.jpg"))
	if err != nil || !bytes.Equal(gotAliceAfterDel, secretPhoto) {
		t.Fatalf("DELETE on Alice  corrupted sibling Alice/person_photo.jpg: err=%v", err)
	}
}

func TestNativePersonPhotoMutationsReturn403LibraryReadOnly(t *testing.T) {
	t.Parallel()
	base := t.TempDir()
	genomes := filepath.Join(base, "genomes")
	browseRoot := filepath.Join(base, "browse")
	aliceDir := filepath.Join(genomes, "Alice")
	stateInBrowse := filepath.Join(browseRoot, "state")
	for _, d := range []string{aliceDir, stateInBrowse} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	_ = os.WriteFile(filepath.Join(aliceDir, "a.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"), 0o644)
	origBytes := encodeTestAlphaPNG(t, 64, 64)
	photoPath := filepath.Join(aliceDir, "person_photo.png")
	_ = os.WriteFile(photoPath, origBytes, 0o600)

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{genomes},
		BrowseRoots:  []string{browseRoot},
		RegistryPath: filepath.Join(stateInBrowse, "library.json"),
	})
	_, client, desktopBase, _, _ := setupP4S4ServerWithRemote(t, Config{
		NativeLibrary: libSvc,
	})
	aliceID := library.PathID(aliceDir)

	upReq, _ := http.NewRequest(http.MethodPost, desktopBase+"/v1/library/people/"+aliceID+"/photo", bytes.NewReader(p4s4JPEGBytes))
	upReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	upReq.Header.Set("Content-Type", "image/jpeg")
	upResp, err := client.Do(upReq)
	if err != nil {
		t.Fatal(err)
	}
	upBody, _ := io.ReadAll(upResp.Body)
	upResp.Body.Close()
	if upResp.StatusCode != http.StatusForbidden || !strings.Contains(string(upBody), `"library_read_only"`) {
		t.Fatalf("expected 403 library_read_only on photo upload, got %d %s", upResp.StatusCode, upBody)
	}

	delReq, _ := http.NewRequest(http.MethodDelete, desktopBase+"/api/next/people/"+aliceID+"/photo", nil)
	delReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	delResp, err := client.Do(delReq)
	if err != nil {
		t.Fatal(err)
	}
	delBody, _ := io.ReadAll(delResp.Body)
	delResp.Body.Close()
	if delResp.StatusCode != http.StatusForbidden || !strings.Contains(string(delBody), `"library_read_only"`) {
		t.Fatalf("expected 403 library_read_only on photo delete, got %d %s", delResp.StatusCode, delBody)
	}

	gotBytes, err := os.ReadFile(photoPath)
	if err != nil || !bytes.Equal(gotBytes, origBytes) {
		t.Fatalf("rejected photo mutations altered existing bytes: err=%v", err)
	}
}

func TestNativeBatchWorkersReceiveOnlyMemberOnlineOnlyApprovals(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	allowed := filepath.Join(tmp, "genomes")
	out1 := filepath.Join(allowed, "out1")
	out2 := filepath.Join(allowed, "out2")
	for _, d := range []string{out1, out2} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	key1 := filepath.Join(allowed, "cloud_one.bam")
	key2 := filepath.Join(allowed, "cloud_two.bam")
	id1 := "11111111-1111-4111-8111-111111111111"
	id2 := "22222222-2222-4222-8222-222222222222"
	unionDigest := jobs.ComputeOnlineOnlyDigest([]string{key1, key2})

	var mu sync.Mutex
	seenApprovals := make(map[string][]string)
	spawner := &staticResultSpawner{
		buildResult: func(spec jobs.WorkerLaunchSpec) map[string]any {
			mu.Lock()
			seenApprovals[spec.JobID] = append([]string(nil), spec.Request.ApprovedOnlineOnly...)
			mu.Unlock()
			return map[string]any{
				"schema":    "wgsextract.result/1",
				"command":   "lineage mt",
				"status":    "ok",
				"exit_code": 0,
			}
		},
	}
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir: filepath.Join(tmp, "state"),
		Allowed:  []string{allowed},
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	wf := &stubWorkflowPreflight{
		batchFn: func(_ context.Context, _ map[string]any, _ bool, _ string, _ jobs.PreflightContext) (*jobs.PreparedAnalysisBatch, error) {
			return &jobs.PreparedAnalysisBatch{
				Members: []jobs.PreparedBatchMember{
					{
						ID: id1,
						PreparedSubmission: jobs.PreparedSubmission{
							Op:              "lineage/mt",
							Kind:            jobs.KindJob,
							Params:          map[string]any{"input": key1, "outdir": out1},
							WriteFolders:    []string{out1},
							OnlineOnlyFiles: []string{"cloud_one.bam"},
							OnlineOnlyKeys:  []string{key1},
						},
					},
					{
						ID: id2,
						PreparedSubmission: jobs.PreparedSubmission{
							Op:              "lineage/mt",
							Kind:            jobs.KindJob,
							Params:          map[string]any{"input": key2, "outdir": out2},
							WriteFolders:    []string{out2},
							OnlineOnlyFiles: []string{"cloud_two.bam"},
							OnlineOnlyKeys:  []string{key2},
						},
					},
				},
				OnlineOnlyFiles:  []string{"cloud_one.bam", "cloud_two.bam"},
				OnlineOnlyKeys:   []string{key1, key2},
				OnlineOnlyDigest: unionDigest,
			}, nil
		},
	}

	_, client, desktopBase, _, _ := setupP4S4ServerWithRemote(t, Config{
		NativeJobManager:   mgr,
		PreflightEvaluator: wf,
		PreflightAllowed:   []string{allowed},
	})
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}
	payload := map[string]any{
		"op": "lineage/mt",
		"jobs": []map[string]any{
			{"id": id1, "params": map[string]any{"input": key1, "outdir": out1}},
			{"id": id2, "params": map[string]any{"input": key2, "outdir": out2}},
		},
	}

	resp, body := doJSON(
		t,
		client,
		http.MethodPost,
		desktopBase+"/api/next/jobs/analysis-batch?allow_online_only=1&online_only_digest="+unionDigest,
		payload,
		desktopHdr,
	)
	if resp.StatusCode != http.StatusAccepted {
		t.Fatalf("expected 202 Accepted for approved batch, got %d %v", resp.StatusCode, body)
	}
	if _, err := mgr.Wait(context.Background(), id1, 5*time.Second); err != nil {
		t.Fatalf("Wait(id1): %v", err)
	}
	if _, err := mgr.Wait(context.Background(), id2, 5*time.Second); err != nil {
		t.Fatalf("Wait(id2): %v", err)
	}

	mu.Lock()
	got1 := seenApprovals[id1]
	got2 := seenApprovals[id2]
	mu.Unlock()

	if !reflect.DeepEqual(got1, []string{key1}) {
		t.Fatalf("worker 1 received wrong ApprovedOnlineOnly: got %v, want [%s]", got1, key1)
	}
	if !reflect.DeepEqual(got2, []string{key2}) {
		t.Fatalf("worker 2 received wrong ApprovedOnlineOnly: got %v, want [%s]", got2, key2)
	}
}

type blockingDeadlineResponseWriter struct {
	hdr            http.Header
	code           int
	firstWriteDone chan struct{}
	deadlineHit    chan struct{}
	onceWrite      sync.Once
	onceDeadline   sync.Once
	mu             sync.Mutex
	writes         int
}

func (w *blockingDeadlineResponseWriter) Header() http.Header {
	if w.hdr == nil {
		w.hdr = make(http.Header)
	}
	return w.hdr
}

func (w *blockingDeadlineResponseWriter) WriteHeader(statusCode int) {
	w.code = statusCode
}

func (w *blockingDeadlineResponseWriter) SetWriteDeadline(_ time.Time) error {
	w.onceDeadline.Do(func() { close(w.deadlineHit) })
	return nil
}

func (w *blockingDeadlineResponseWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	w.writes++
	n := w.writes
	w.mu.Unlock()
	if n == 1 {
		w.onceWrite.Do(func() { close(w.firstWriteDone) })
		<-w.deadlineHit
		return 0, errors.New("write deadline exceeded")
	}
	return len(p), nil
}

func TestNativePersonPhotoStreamInterruptsBlockedWriteOnCancellation(t *testing.T) {
	t.Parallel()
	base := realServerTempDir(t)
	root := filepath.Join(base, "genomes")
	stateDir := filepath.Join(base, "state")
	aliceDir := filepath.Join(root, "Alice")
	for _, d := range []string{stateDir, aliceDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	_ = os.WriteFile(filepath.Join(aliceDir, "a.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"), 0o644)
	// Make a >128 KiB JPEG so streaming takes multiple chunks.
	bigJPEG := encodeTestJPEG(t, 1200, 900)
	_ = os.WriteFile(filepath.Join(aliceDir, "person_photo.jpg"), bigJPEG, 0o644)

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(stateDir, "library.json"),
	})
	srv, _, _, _, _ := setupP4S4ServerWithRemote(t, Config{
		NativeLibrary: libSvc,
	})
	ws := acquireTestWorkspace(t, srv).mustSnapshot()

	ctx, cancel := context.WithCancel(context.Background())
	req := httptest.NewRequest(http.MethodGet, "/api/next/people/"+library.PathID(aliceDir)+"/photo", nil).WithContext(ctx)
	bw := &blockingDeadlineResponseWriter{
		firstWriteDone: make(chan struct{}),
		deadlineHit:    make(chan struct{}),
	}

	panicVal := make(chan any, 1)
	go func() {
		defer func() {
			panicVal <- recover()
		}()
		srv.handleNativePersonPhotoRead(bw, req, ws, libSvc, library.PathID(aliceDir), false, false)
	}()

	select {
	case <-bw.firstWriteDone:
	case <-time.After(3 * time.Second):
		cancel()
		t.Fatal("timed out waiting for photo stream Write to start")
	}

	// Cancel context (simulating remote session revocation) while Write is blocked.
	cancel()

	select {
	case <-bw.deadlineHit:
	case <-time.After(2 * time.Second):
		t.Fatal("expected SetWriteDeadline to interrupt blocked photo Write immediately on cancellation")
	}

	select {
	case p := <-panicVal:
		if p != http.ErrAbortHandler {
			t.Fatalf("expected http.ErrAbortHandler panic on canceled stream, got %v", p)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for photo handler to abort")
	}
}

func TestNativePersonPhotoThumbnailsETagCachingAndInvalidation(t *testing.T) {
	t.Parallel()
	base := realServerTempDir(t)
	root := filepath.Join(base, "genomes")
	stateDir := filepath.Join(base, "state")
	aliceDir := filepath.Join(root, "Alice")
	for _, d := range []string{stateDir, aliceDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	_ = os.WriteFile(filepath.Join(aliceDir, "a.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"), 0o644)
	bigJPEG := encodeTestJPEG(t, 800, 600)
	_ = os.WriteFile(filepath.Join(aliceDir, "person_photo.jpg"), bigJPEG, 0o644)

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(stateDir, "library.json"),
	})
	_, client, desktopBase, remoteBase, remoteCookie := setupP4S4ServerWithRemote(t, Config{
		NativeLibrary: libSvc,
	})
	aliceID := library.PathID(aliceDir)

	// 1. Original GET returns full JPEG and raw ETag.
	origReq, _ := http.NewRequest(http.MethodGet, desktopBase+"/v1/library/people/"+aliceID+"/photo", nil)
	origReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	origResp, err := client.Do(origReq)
	if err != nil {
		t.Fatal(err)
	}
	origBody, _ := io.ReadAll(origResp.Body)
	origResp.Body.Close()
	if origResp.StatusCode != http.StatusOK || !bytes.Equal(origBody, bigJPEG) {
		t.Fatalf("original photo GET failed: %d len=%d", origResp.StatusCode, len(origBody))
	}
	origETag := origResp.Header.Get("ETag")
	rawETag := strings.Trim(origETag, `"`)

	// 2. GET ?size=64 on /v1 returns resized <=64x64 JPEG with "-t64" ETag and caches on disk.
	t64Req, _ := http.NewRequest(http.MethodGet, desktopBase+"/v1/library/people/"+aliceID+"/photo?size=64", nil)
	t64Req.Header.Set(auth.APITokenHeader, testDesktopToken)
	t64Resp, err := client.Do(t64Req)
	if err != nil {
		t.Fatal(err)
	}
	t64Body, _ := io.ReadAll(t64Resp.Body)
	t64Resp.Body.Close()
	wantT64ETag := `"` + rawETag + `-t64"`
	if t64Resp.StatusCode != http.StatusOK || t64Resp.Header.Get("ETag") != wantT64ETag || t64Resp.Header.Get("Content-Type") != "image/jpeg" {
		t.Fatalf("size=64 response unexpected: status=%d etag=%q ct=%q", t64Resp.StatusCode, t64Resp.Header.Get("ETag"), t64Resp.Header.Get("Content-Type"))
	}
	if len(t64Body) >= len(bigJPEG) {
		t.Fatalf("expected thumbnail (%d bytes) to be smaller than original (%d bytes)", len(t64Body), len(bigJPEG))
	}
	cfg64, err := jpeg.DecodeConfig(bytes.NewReader(t64Body))
	if err != nil || cfg64.Width != 64 || cfg64.Height != 48 {
		t.Fatalf("size=64 thumbnail dimensions wrong: %dx%d err=%v", cfg64.Width, cfg64.Height, err)
	}
	cacheFile := filepath.Join(stateDir, "photo_thumbs", aliceID, rawETag+"-64.jpg")
	if _, err := os.Stat(cacheFile); err != nil {
		t.Fatalf("expected cached thumbnail at %s, stat err=%v", cacheFile, err)
	}

	// 3. Remote GET /api/next/people/{id}/photo?size=256 returns resized <=256x256 JPEG with "-t256" ETag and 304 on If-None-Match.
	t256Req, _ := http.NewRequest(http.MethodGet, remoteBase+"/api/next/people/"+aliceID+"/photo?v=1&size=256", nil)
	t256Req.AddCookie(remoteCookie)
	t256Resp, err := client.Do(t256Req)
	if err != nil {
		t.Fatal(err)
	}
	t256Body, _ := io.ReadAll(t256Resp.Body)
	t256Resp.Body.Close()
	wantT256ETag := `"` + rawETag + `-t256"`
	if t256Resp.StatusCode != http.StatusOK || t256Resp.Header.Get("ETag") != wantT256ETag {
		t.Fatalf("remote size=256 unexpected: status=%d etag=%q", t256Resp.StatusCode, t256Resp.Header.Get("ETag"))
	}
	cfg256, err := jpeg.DecodeConfig(bytes.NewReader(t256Body))
	if err != nil || cfg256.Width != 256 || cfg256.Height != 192 {
		t.Fatalf("size=256 thumbnail dimensions wrong: %dx%d err=%v", cfg256.Width, cfg256.Height, err)
	}

	condReq, _ := http.NewRequest(http.MethodGet, remoteBase+"/api/next/people/"+aliceID+"/photo?size=256", nil)
	condReq.AddCookie(remoteCookie)
	condReq.Header.Set("If-None-Match", wantT256ETag)
	condResp, err := client.Do(condReq)
	if err != nil {
		t.Fatal(err)
	}
	condResp.Body.Close()
	if condResp.StatusCode != http.StatusNotModified {
		t.Fatalf("expected 304 for matching thumbnail ETag, got %d", condResp.StatusCode)
	}

	// 4. Uploading a transparent PNG invalidates cached JPEG thumbnails and serves a PNG thumbnail.
	alphaPNG := encodeTestAlphaPNG(t, 400, 200)
	upReq, _ := http.NewRequest(http.MethodPost, desktopBase+"/v1/library/people/"+aliceID+"/photo", bytes.NewReader(alphaPNG))
	upReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	upReq.Header.Set("Content-Type", "image/png")
	upResp, err := client.Do(upReq)
	if err != nil {
		t.Fatal(err)
	}
	upResp.Body.Close()
	if upResp.StatusCode != http.StatusOK {
		t.Fatalf("upload PNG failed: %d", upResp.StatusCode)
	}
	if _, err := os.Stat(cacheFile); !os.IsNotExist(err) {
		t.Fatalf("expected old cached thumbnail to be invalidated on upload, stat err=%v", err)
	}

	pngT64Req, _ := http.NewRequest(http.MethodGet, desktopBase+"/v1/library/people/"+aliceID+"/photo?size=64", nil)
	pngT64Req.Header.Set(auth.APITokenHeader, testDesktopToken)
	pngT64Resp, err := client.Do(pngT64Req)
	if err != nil {
		t.Fatal(err)
	}
	pngT64Body, _ := io.ReadAll(pngT64Resp.Body)
	pngT64Resp.Body.Close()
	if pngT64Resp.StatusCode != http.StatusOK || pngT64Resp.Header.Get("Content-Type") != "image/png" {
		t.Fatalf("expected PNG thumbnail after alpha PNG upload, got %d ct=%q", pngT64Resp.StatusCode, pngT64Resp.Header.Get("Content-Type"))
	}
	pcfg, err := png.DecodeConfig(bytes.NewReader(pngT64Body))
	if err != nil || pcfg.Width != 64 || pcfg.Height != 32 {
		t.Fatalf("PNG thumbnail dimensions wrong: %dx%d err=%v", pcfg.Width, pcfg.Height, err)
	}

	// 5. When stateDir is inside AllowedRoots, GET ?size=64 still returns a thumbnail but NEVER writes into stateDir/photo_thumbs.
	inRootState := filepath.Join(root, "nested_state")
	if err := os.MkdirAll(inRootState, 0o700); err != nil {
		t.Fatal(err)
	}
	roLibSvc := library.NewService(library.Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(inRootState, "library.json"),
	})
	_, roClient, roDesktopBase, _, _ := setupP4S4ServerWithRemote(t, Config{
		NativeLibrary: roLibSvc,
	})
	roReq, _ := http.NewRequest(http.MethodGet, roDesktopBase+"/v1/library/people/"+aliceID+"/photo?size=64", nil)
	roReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	roResp, err := roClient.Do(roReq)
	if err != nil {
		t.Fatal(err)
	}
	roResp.Body.Close()
	if roResp.StatusCode != http.StatusOK {
		t.Fatalf("read-only state GET thumbnail expected 200, got %d", roResp.StatusCode)
	}
	if _, err := os.Stat(filepath.Join(inRootState, "photo_thumbs")); !os.IsNotExist(err) {
		t.Fatalf("GET thumbnail must not write cache into state dir inside library root, stat err=%v", err)
	}
}
