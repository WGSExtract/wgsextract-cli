//go:build windows

package viewer

import (
	"bytes"
	"context"
	"encoding/binary"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func TestFileStoreSameStampContentRevision(t *testing.T) {
	path := filepath.Join(t.TempDir(), "track.bam")
	if err := os.WriteFile(path, []byte("first"), 0600); err != nil {
		t.Fatal(err)
	}
	store := NewFileStore(nil)
	grant, err := store.GrantWithOptions(context.Background(), GrantOptions{TrackFiles: []string{path}, RootKey: "key"})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("other"), 0600); err != nil {
		t.Fatal(err)
	}
	meta, err := confined.StatPath(path, true)
	if err != nil {
		t.Fatal(err)
	}
	// Deterministically model a metadata collision without changing the revision
	// retained from the original confined handle.
	for id, file := range store.sessions[grant.ID].files {
		file.mtimeNs = meta.MtimeNs
		file.ctimeNs = meta.CtimeNs
		store.sessions[grant.ID].files[id] = file
	}
	req := httptest.NewRequest(http.MethodGet, grant.URLs[path], nil)
	req.Header.Set(TokenHeader, grant.Headers[strings.ToLower(TokenHeader)])
	if err := store.Serve(httptest.NewRecorder(), req, grant.URLs[path], nil, "key"); err == nil || err.Status != http.StatusConflict {
		t.Fatalf("same-stamp edit accepted: %+v", err)
	}
}

func TestParseFileUSNRecord(t *testing.T) {
	for _, version := range []uint16{2, 3} {
		offset := 24
		if version == 3 {
			offset = 40
		}
		record := make([]byte, offset+8)
		binary.LittleEndian.PutUint32(record[:4], uint32(len(record)))
		binary.LittleEndian.PutUint16(record[4:6], version)
		binary.LittleEndian.PutUint64(record[offset:], 123456)
		if usn, ok := parseFileUSNRecord(record); !ok || usn != 123456 {
			t.Fatalf("v%d: usn=%d ok=%v", version, usn, ok)
		}
		if _, ok := parseFileUSNRecord(record[:len(record)-1]); ok {
			t.Fatalf("v%d: accepted truncated record", version)
		}
	}
	if _, ok := parseFileUSNRecord(nil); ok {
		t.Fatal("accepted empty record")
	}
}

func TestFileStoreUSNDetectsInteriorSameStampEdit(t *testing.T) {
	assertFileStoreRevisionEdit(t, true)
}

func TestFileStoreBoundedRevisionWithoutUSN(t *testing.T) {
	assertFileStoreRevisionEdit(t, false)
}

func assertFileStoreRevisionEdit(t *testing.T, requireUSN bool) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "large.bam")
	raw := bytes.Repeat([]byte{'a'}, 256<<10)
	if err := os.WriteFile(path, raw, 0600); err != nil {
		t.Fatal(err)
	}
	store := NewFileStore(nil)
	grant, err := store.GrantWithOptions(context.Background(), GrantOptions{TrackFiles: []string{path}, RootKey: "key"})
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodGet, grant.URLs[path], nil)
	req.Header.Set(TokenHeader, grant.Headers[strings.ToLower(TokenHeader)])
	rec := httptest.NewRecorder()
	if got := store.Serve(rec, req, grant.URLs[path], nil, "key"); got != nil || rec.Code != http.StatusOK || !bytes.Equal(rec.Body.Bytes(), raw) {
		t.Fatalf("unchanged file must serve successfully: err=%+v status=%d", got, rec.Code)
	}
	var original fileRevision
	for _, file := range store.sessions[grant.ID].files {
		original = file.revision
	}
	t.Logf("volume=%s path=%s USN_available=%v USN=%d requireUSN=%v", filepath.VolumeName(path), path, original.usn != 0, original.usn, requireUSN)
	if requireUSN && original.usn == 0 {
		t.Skip("volume has no file USN; interior edits are outside bounded-fingerprint coverage")
	}
	if !requireUSN && original.usn != 0 {
		t.Skip("volume supplies a USN; fallback is exercised on journal-off volumes")
	}
	if !requireUSN {
		want, err := boundedFileDigest(bytes.NewReader(raw), int64(len(raw)))
		if err != nil || original.digest != want {
			t.Fatalf("grant did not record bounded fingerprint: err=%v", err)
		}
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	f, err := os.OpenFile(path, os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	offset := int64(0)
	if requireUSN {
		offset = 128 << 10
	}
	_, writeErr := f.WriteAt([]byte{'b'}, offset)
	closeErr := f.Close()
	if writeErr != nil || closeErr != nil {
		t.Fatalf("write: %v close: %v", writeErr, closeErr)
	}
	if err := os.Chtimes(path, info.ModTime(), info.ModTime()); err != nil {
		t.Fatal(err)
	}
	// Hold a strict-share read handle across the final assertions and Serve so
	// a late writer cannot supply a false-positive conflict.
	vf, err := openLocalViewerFile(context.Background(), path, LocalViewerPath, true, false, dataless.IsOnlineOnlyPath)
	if err != nil {
		t.Fatal(err)
	}
	defer vf.Close()
	for id, file := range store.sessions[grant.ID].files {
		file.mtimeNs, file.ctimeNs = vf.meta.MtimeNs, vf.meta.CtimeNs
		store.sessions[grant.ID].files[id] = file
		if !vf.meta.IsRegular || !file.id.Valid() || vf.meta.ObjectID() != file.id || vf.meta.Size != file.size || vf.meta.MtimeNs != file.mtimeNs || vf.meta.CtimeNs != file.ctimeNs {
			t.Fatal("edited file metadata does not match grant")
		}
	}
	revision, err := readFileRevision(vf.file, vf.meta)
	if err != nil {
		t.Fatal(err)
	}
	if requireUSN {
		if revision.usn == 0 || revision.usn == original.usn {
			t.Fatalf("interior edit did not change available USN: before=%d after=%d", original.usn, revision.usn)
		}
	} else if revision.usn != 0 || revision.digest == original.digest {
		t.Fatal("bounded fingerprint did not detect edge edit")
	}
	got := store.Serve(httptest.NewRecorder(), req, grant.URLs[path], nil, "key")
	if got == nil || got.Status != http.StatusConflict || got.Message != "Viewer file changed. Open it again." {
		t.Fatalf("revision edit not rejected with file-changed conflict: %+v", got)
	}
}
