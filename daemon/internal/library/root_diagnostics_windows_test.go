package library

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestWindowsJunctionRootDiagnostic(t *testing.T) {
	base := t.TempDir()
	real := filepath.Join(base, "real")
	link := filepath.Join(base, "junction")
	if err := os.Mkdir(real, 0700); err != nil {
		t.Fatal(err)
	}
	if output, err := exec.Command("cmd.exe", "/d", "/c", "mklink", "/J", link, real).CombinedOutput(); err != nil {
		t.Fatalf("junction: %v %s", err, output)
	}
	svc := NewService(Options{AllowedRoots: []string{link}})
	t.Cleanup(func() { _ = svc.Close() })
	snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil || len(snap.RootDiagnostics) != 1 || snap.RootDiagnostics[0].Reason != "link" || snap.RootDiagnostics[0].SuggestedFolder != real {
		t.Fatalf("snapshot=%+v err=%v", snap, err)
	}
}

func TestWindowsVolumeGUIDLinkHasNoPathSuggestion(t *testing.T) {
	link := filepath.Join(t.TempDir(), "volume-link")
	linkPtr, err := syscall.UTF16PtrFromString(link)
	if err != nil {
		t.Fatal(err)
	}
	targetPtr, err := syscall.UTF16PtrFromString(`\\?\Volume{00000000-0000-0000-0000-000000000000}\`)
	if err != nil {
		t.Fatal(err)
	}
	if err := syscall.CreateSymbolicLink(linkPtr, targetPtr, 1); err != nil {
		t.Skipf("directory symlink unavailable: %v", err)
	}
	d := diagnoseRootFailure(link, confined.ErrSymlink)
	if d.Reason != "link" || d.SuggestedFolder != "" {
		t.Fatalf("unexpected volume hint: %+v", d)
	}
}
