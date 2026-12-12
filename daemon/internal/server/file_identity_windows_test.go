//go:build windows

package server

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"syscall"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

// P1 #5: On Windows, file identity must capture real volume serial, file index (Ino),
// and ChangeTime from the open handle so equal-size/equal-mtime replacements are caught
// and active writers fail with sharing conflict (409) instead of serving deferred mtimes.
func TestWindowsFileIdentityReplacementAndActiveWriter(t *testing.T) {
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	p1 := filepath.Join(root, "sample.bin")
	if err := os.WriteFile(p1, []byte("aaaa1111"), 0o600); err != nil {
		t.Fatal(err)
	}
	origInfo, err := os.Stat(p1)
	if err != nil {
		t.Fatal(err)
	}
	origMtime := origInfo.ModTime()

	f1, id1, _, err := openConfinedRegularFile(context.Background(), p1, []string{root}, true, nil)
	if err != nil {
		t.Fatalf("open p1: %v", err)
	}
	_ = f1.Close()
	if id1.Dev == 0 || id1.Ino == 0 {
		t.Fatalf("expected non-zero Windows volume/file ID, got %+v", id1)
	}

	// Replace with a brand-new file of the EXACT same size and preserved mtime.
	p2 := filepath.Join(root, "replacement.bin")
	if err := os.WriteFile(p2, []byte("bbbb2222"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(p2, origMtime, origMtime); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(p1); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(p2, p1); err != nil {
		t.Fatal(err)
	}

	f2, id2, _, err := openConfinedRegularFile(context.Background(), p1, []string{root}, true, nil)
	if err != nil {
		t.Fatalf("open replaced p1: %v", err)
	}
	_ = f2.Close()
	if fileIdentityEqual(id1, id2) {
		t.Fatalf("equal-size/equal-mtime replacement must not match identity: id1=%+v id2=%+v", id1, id2)
	}
	if fileIdentityHexETag(id1) == fileIdentityHexETag(id2) {
		t.Fatalf("equal-size/equal-mtime replacement must produce a different strong ETag")
	}

	// Active writer holding write access: viewer-file strictShare must reject with 409!
	ptr, _ := syscall.UTF16PtrFromString(p1)
	writerHandle, err := syscall.CreateFile(
		ptr,
		syscall.GENERIC_WRITE,
		syscall.FILE_SHARE_READ|syscall.FILE_SHARE_WRITE,
		nil,
		syscall.OPEN_EXISTING,
		syscall.FILE_ATTRIBUTE_NORMAL,
		0,
	)
	if err != nil {
		t.Fatalf("CreateFile writer: %v", err)
	}
	defer syscall.CloseHandle(writerHandle)

	_, _, _, busyErr := openConfinedRegularFile(context.Background(), p1, []string{root}, true, nil)
	if !errors.Is(busyErr, errFileBusy) {
		t.Fatalf("expected errFileBusy when active writer holds file, got: %v", busyErr)
	}

	srv, err := New(Config{
		APIToken:           testDesktopToken,
		ViewerFilesEnabled: true,
		ViewerAllowedRoots: []string{root},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))

	resp, _ := doRawJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/viewer-file?path="+url.QueryEscape(p1), nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("expected 409 on active writer, got %d", resp.StatusCode)
	}
}
