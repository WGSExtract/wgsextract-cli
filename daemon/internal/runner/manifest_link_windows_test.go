package runner

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestManifestLinkedFolderDiagnostic(t *testing.T) {
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	real := filepath.Join(root, "real space-é")
	link := filepath.Join(root, "link")
	if err := os.Mkdir(real, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(real, "manifest.json"), []byte(`{"id":"test"}`), 0600); err != nil {
		t.Fatal(err)
	}
	if output, err := exec.Command("cmd.exe", "/d", "/c", "mklink", "/J", link, real).CombinedOutput(); err != nil {
		t.Fatalf("create test junction: %v: %s", err, output)
	}
	_, rawErr := LoadManifestFromRootWithOptions(context.Background(), link, nil)
	if rawErr == nil || rawErr.Error() != "read manifest.json: "+confined.ErrSymlink.Error() {
		t.Fatalf("HTTP-loader error changed: %v", rawErr)
	}
	_, err = LoadManifestFromRoot(link)
	want := fmt.Sprintf("folder %q is a link; use the real path %q", link, real)
	if err == nil || !strings.HasPrefix(err.Error(), want+": ") {
		t.Fatalf("error = %v; want %q", err, want)
	}
	if _, err := LoadManifestFromRoot(real); err != nil {
		t.Fatal(err)
	}
	nested := filepath.Join(real, "nested")
	if err := os.Mkdir(nested, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(nested, "manifest.json"), []byte(`{"id":"nested"}`), 0600); err != nil {
		t.Fatal(err)
	}
	alias := filepath.Join(link, "nested")
	_, err = LoadManifestFromRoot(alias)
	want = fmt.Sprintf("folder %q is a link; use the real path %q", link, nested)
	if err == nil || !strings.HasPrefix(err.Error(), want+": ") {
		t.Fatalf("ancestor diagnostic = %v; want %q", err, want)
	}

}

func TestManifestLinkHintDoesNotFollowUNC(t *testing.T) {
	root := t.TempDir()
	link := filepath.Join(root, "remote-link")
	linkPtr, err := syscall.UTF16PtrFromString(link)
	if err != nil {
		t.Fatal(err)
	}
	targetPtr, err := syscall.UTF16PtrFromString(`\\server\share\not-opened`)
	if err != nil {
		t.Fatal(err)
	}
	if err := syscall.CreateSymbolicLink(linkPtr, targetPtr, 1); err != nil {
		t.Skipf("directory symlink creation unavailable: %v", err)
	}
	err = manifestFolderDiagnostic(filepath.Join(link, "bundle"), confined.ErrSymlink)
	want := fmt.Sprintf("folder %q is a link; use the real folder instead: ", link)
	if err == nil || !strings.HasPrefix(err.Error(), want) || strings.Contains(err.Error(), "server") {
		t.Fatalf("diagnostic = %v", err)
	}
}

func TestManifestMissingFileKeepsDiagnostic(t *testing.T) {
	root := t.TempDir()
	_, original := LoadManifestFromRootWithOptions(context.Background(), root, nil)
	_, hinted := LoadManifestFromRoot(root)
	if original == nil || hinted == nil || hinted.Error() != original.Error() {
		t.Fatalf("original=%v hinted=%v", original, hinted)
	}
}

func TestManifestInvalidJSONBehindLinkKeepsParseDiagnostic(t *testing.T) {
	root := t.TempDir()
	real := filepath.Join(root, "real")
	if err := os.Mkdir(real, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(real, "manifest.json"), []byte(`{"id":`), 0600); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(root, "link")
	linkPtr, err := syscall.UTF16PtrFromString(link)
	if err != nil {
		t.Fatal(err)
	}
	targetPtr, err := syscall.UTF16PtrFromString(real)
	if err != nil {
		t.Fatal(err)
	}
	if err := syscall.CreateSymbolicLink(linkPtr, targetPtr, 1); err != nil {
		t.Skipf("directory symlink creation unavailable: %v", err)
	}
	_, original := LoadManifestFromRootWithOptions(context.Background(), link, nil)
	if original == nil || !strings.HasPrefix(original.Error(), "parse manifest.json: ") {
		t.Fatalf("parse error = %v", original)
	}
	_, diagnostic := LoadManifestFromRoot(link)
	if diagnostic == nil || diagnostic.Error() != original.Error() {
		t.Fatalf("diagnostic = %v, want %v", diagnostic, original)
	}
}
