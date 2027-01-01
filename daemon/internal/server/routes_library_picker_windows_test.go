package server

import (
	"encoding/json"
	"maps"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"unsafe"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func TestLibraryPickerMatchWindows(t *testing.T) {
	root := realServerTempDir(t)
	name := filepath.Join(root, "Sample.bam")
	if err := os.WriteFile(name, buildServerTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"), 0600); err != nil {
		t.Fatal(err)
	}
	lib := library.NewService(library.Options{AllowedRoots: []string{root}, MyGenomesRoot: root})
	srv, err := New(Config{APIToken: testDesktopToken, WorkspaceDir: t.TempDir(), NativeLibrary: lib})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}
	resp, raw := doJSONString(t, ts.Client(), http.MethodGet, ts.URL+"/v1/library?include_unlisted=1", nil, headers)
	var snap library.Library
	if resp.StatusCode != 200 || json.Unmarshal([]byte(raw), &snap) != nil || len(snap.People) != 1 || len(snap.People[0].Files) != 1 {
		t.Fatalf("expected one assigned file: %s", raw)
	}
	scope := resp.Header.Get("X-WGSE-Picker-Scope")
	alias := filepath.Join(root, "sample.BAM")
	endpoint := ts.URL + "/api/next/library/picker-match"
	check := func(path, person, scope string, want map[string]string) {
		t.Helper()
		body := map[string]string{"path": path, "person_id": person, "scope": scope}
		resp, raw := doJSONString(t, ts.Client(), http.MethodPost, endpoint, body, headers)
		var got map[string]string
		if resp.StatusCode != 200 || json.Unmarshal([]byte(raw), &got) != nil || !maps.Equal(got, want) {
			t.Fatalf("picker match for %q: got %d %s, want %v", path, resp.StatusCode, raw, want)
		}
	}
	person := snap.People[0]
	want := map[string]string{"file_id": person.Files[0].ID, "person_id": person.ID}
	check(alias, "", scope, want)
	check(alias, person.ID, scope, want)
	check(filepath.ToSlash(alias), "", scope, want)
	check(strings.ToUpper(alias), "", scope, want)
	check(name, "", scope, nil)
	check(filepath.ToSlash(name), "", scope, nil)
	check(root+`\.\sample.BAM`, "", scope, nil)
	check(alias, "wrong-person", scope, nil)
	check(alias, "", scope+"other", nil)
	check(filepath.Join(root, "different.bam"), "", scope, nil)
	body := map[string]string{"path": alias, "scope": scope, "person_id": ""}
	resp, _ = doJSONString(t, ts.Client(), http.MethodPost, endpoint, body, nil)
	if resp.StatusCode != http.StatusUnauthorized && resp.StatusCode != http.StatusForbidden {
		t.Fatalf("unauthenticated request returned %d", resp.StatusCode)
	}
	// A different workspace generation with the same catalog must not reuse the proof.
	srv.UpdateNativeLibrary(lib)
	resp, _ = doJSONString(t, ts.Client(), http.MethodGet, ts.URL+"/v1/library?include_unlisted=1", nil, headers)
	check(alias, "", scope, nil)
	scope = resp.Header.Get("X-WGSE-Picker-Scope")
	check(alias, "", scope, want)
	lib.Invalidate()
	check(alias, "", scope, nil)
}

func TestLibraryPickerMatchRequiresUniqueLiveRecord(t *testing.T) {
	root := realServerTempDir(t)
	name := filepath.Join(root, "Sample.bam")
	alias := filepath.Join(root, "sample.bam")
	if err := os.WriteFile(name, []byte("fixture"), 0600); err != nil {
		t.Fatal(err)
	}
	roots := []string{root}
	rows := []library.PickerCandidate{
		{PersonID: "a", FileID: "one", Location: name},
		{PersonID: "b", FileID: "two", Location: name},
	}
	if livePickerMatch(alias, rows, roots) != nil || livePickerMatch(alias, rows[:1], []string{t.TempDir()}) != nil {
		t.Fatal("ambiguous or out-of-scope match")
	}
	if err := os.Remove(name); err != nil {
		t.Fatal(err)
	}
	if livePickerMatch(alias, rows[:1], roots) != nil {
		t.Fatal("missing file matched")
	}
}

func TestLibraryPickerMatchCaseSensitiveSiblings(t *testing.T) {
	root := realServerTempDir(t)
	// FileCaseSensitiveInfo applies to this fresh, empty test directory only.
	ptr, err := syscall.UTF16PtrFromString(root)
	if err != nil {
		t.Fatal(err)
	}
	h, err := syscall.CreateFile(ptr, 0x80|0x100, 7, nil, syscall.OPEN_EXISTING, syscall.FILE_FLAG_BACKUP_SEMANTICS, 0)
	if err != nil {
		t.Fatal(err)
	}
	flags := uint32(1)
	set := syscall.NewLazyDLL("kernel32.dll").NewProc("SetFileInformationByHandle")
	ok, _, setErr := set.Call(uintptr(h), 23, uintptr(unsafe.Pointer(&flags)), 4)
	syscall.CloseHandle(h)
	if ok == 0 {
		t.Skipf("case-sensitive directories unavailable: %v", setErr)
	}
	upper, lower := filepath.Join(root, "Sample.bam"), filepath.Join(root, "sample.bam")
	rows := []library.PickerCandidate{{FileID: "only-registered", Location: upper}}
	for _, path := range []string{upper, lower} {
		p, err := syscall.UTF16PtrFromString(path)
		if err != nil {
			t.Fatal(err)
		}
		file, err := syscall.CreateFile(p, syscall.GENERIC_WRITE, 7, nil, syscall.CREATE_NEW, 0x01000000, 0)
		if err != nil {
			t.Fatal(err)
		}
		syscall.CloseHandle(file)
		if path == upper && livePickerMatch(lower, rows, []string{root}) != nil {
			t.Fatal("nonexistent case-sensitive sibling matched the registered file")
		}
	}
	if livePickerMatch(lower, rows, []string{root}) != nil {
		t.Fatal("unregistered case-sensitive sibling matched the registered file")
	}
	granted := filepath.Join(root, "Folder")
	other := filepath.Join(root, "folder")
	for _, folder := range []string{granted, other} {
		if err := os.Mkdir(folder, 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(folder, "file.bam"), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if _, ok := pickerIdentity(filepath.Join(other, "file.bam"), []string{granted}); ok {
		t.Fatal("root substitution crossed into a distinct case-sensitive sibling")
	}
	rows[0].Location = filepath.Join(granted, "file.bam")
	if livePickerMatch(filepath.Join(other, "file.bam"), rows, []string{root}) != nil {
		t.Fatal("case-sensitive intermediate directory was ignored")
	}
}
