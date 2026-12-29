//go:build windows

package viewer

import (
	"context"
	"encoding/binary"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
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
