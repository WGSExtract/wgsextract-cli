package opener

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

func TestPlatformCommandsAndValidation(t *testing.T) {
	if got := SystemOpener("linux"); got != "xdg-open" {
		t.Fatalf("linux opener = %q", got)
	}
	if got := SystemOpener("darwin"); got != "/usr/bin/open" {
		t.Fatalf("darwin opener = %q", got)
	}
	if got := SystemOpener("windows"); got != "explorer.exe" {
		t.Fatalf("windows opener = %q", got)
	}

	// Reveal on Linux opens parent folder.
	linuxRev, err := RevealCommand("/tmp/results/sample.vcf.gz", "linux")
	if err != nil {
		t.Fatalf("linux RevealCommand: %v", err)
	}
	if linuxRev.Executable != "xdg-open" || len(linuxRev.Args) != 1 || linuxRev.Args[0] != "/tmp/results" {
		t.Fatalf("unexpected linux reveal command: %+v", linuxRev)
	}

	// Reveal on macOS uses /usr/bin/open -R.
	macRev, err := RevealCommand("/tmp/results/sample.vcf.gz", "darwin")
	if err != nil {
		t.Fatalf("darwin RevealCommand: %v", err)
	}
	if macRev.Executable != "/usr/bin/open" || len(macRev.Args) != 2 || macRev.Args[0] != "-R" || macRev.Args[1] != "/tmp/results/sample.vcf.gz" {
		t.Fatalf("unexpected darwin reveal command: %+v", macRev)
	}

	// Reveal on Windows uses verbatim explorer.exe /select,"...".
	winRev, err := RevealCommand(`C:\data\my results\sample.vcf.gz`, "windows")
	if err != nil {
		t.Fatalf("windows RevealCommand: %v", err)
	}
	if winRev.Executable != "explorer.exe" || !winRev.Explorer || !winRev.WindowsVerbatim {
		t.Fatalf("unexpected windows reveal flags: %+v", winRev)
	}
	wantWinArg := `/select,"C:\data\my results\sample.vcf.gz"`
	if len(winRev.Args) != 1 || winRev.Args[0] != wantWinArg {
		t.Fatalf("windows reveal arg = %q, want %q", winRev.Args, wantWinArg)
	}

	// Windows reveal rejects embedded quotes and control chars.
	if _, err := RevealCommand(`C:\bad"quote\file.txt`, "windows"); !errors.Is(err, ErrInvalidPath) {
		t.Fatalf("expected ErrInvalidPath for quote on windows, got %v", err)
	}
	for _, bad := range []string{"", "bad\x00path", "bad\npath", "bad\rpath", "bad\tpath"} {
		if _, err := OpenFileCommand(bad, "linux"); !errors.Is(err, ErrInvalidPath) {
			t.Fatalf("expected ErrInvalidPath for %q, got %v", bad, err)
		}
	}

	// URL validation allows only http/https with host.
	urlCmd, err := OpenURLCommand("https://example.org/docs/guide", "linux")
	if err != nil || urlCmd.Executable != "xdg-open" || urlCmd.Args[0] != "https://example.org/docs/guide" {
		t.Fatalf("OpenURLCommand valid failed: cmd=%+v err=%v", urlCmd, err)
	}
	for _, badURL := range []string{"file:///etc/passwd", "javascript:alert(1)", "http://", "https://example.org\nfoo"} {
		if _, err := OpenURLCommand(badURL, "linux"); !errors.Is(err, ErrInvalidURL) {
			t.Fatalf("expected ErrInvalidURL for %q, got %v", badURL, err)
		}
	}
}

func TestResultPathsAuthorizationAndOpen(t *testing.T) {
	dir := t.TempDir()
	allowed := filepath.Join(dir, "report.html")
	if err := os.WriteFile(allowed, []byte("<h1>ok</h1>"), 0o644); err != nil {
		t.Fatalf("write file: %v", err)
	}
	other := filepath.Join(dir, "other.html")
	if err := os.WriteFile(other, []byte("<h1>no</h1>"), 0o644); err != nil {
		t.Fatalf("write other: %v", err)
	}

	rp := NewResultPaths()
	rp.Remember(dir, "report.html")

	var launched []Command
	opts := Options{
		Launcher: func(_ context.Context, cmd Command, _ Options) error {
			launched = append(launched, cmd)
			return nil
		},
	}

	// Unauthorized file is rejected.
	if err := rp.OpenAuthorized(context.Background(), other, false, dir, opts); !errors.Is(err, ErrPathNotAuthorized) {
		t.Fatalf("expected ErrPathNotAuthorized, got %v", err)
	}

	// Authorized file succeeds.
	if err := rp.OpenAuthorized(context.Background(), "report.html", true, dir, opts); err != nil {
		t.Fatalf("OpenAuthorized failed: %v", err)
	}
	if len(launched) != 1 {
		t.Fatalf("expected 1 launched command, got %d", len(launched))
	}

	// Missing file returns os.ErrNotExist.
	rp.Remember(dir, "missing.html")
	if err := rp.OpenAuthorized(context.Background(), "missing.html", false, dir, opts); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected os.ErrNotExist, got %v", err)
	}
}

func TestResultPathsRelativeBaseDirAndWindowsUNCRejection(t *testing.T) {
	// P2-2a: Relative baseDir resolves once to a clean absolute path.
	cwd, err := os.Getwd()
	if err != nil {
		t.Fatalf("Getwd: %v", err)
	}
	subDir := t.TempDir()
	relBase, err := filepath.Rel(cwd, subDir)
	if err != nil {
		t.Skipf("cannot express %s relative to %s: %v", subDir, cwd, err)
	}
	filePath := filepath.Join(subDir, "summary.html")
	if err := os.WriteFile(filePath, []byte("ok"), 0o644); err != nil {
		t.Fatalf("write file: %v", err)
	}

	rp := NewResultPaths()
	rp.Remember(relBase, "summary.html")

	var launched Command
	opts := Options{
		Launcher: func(_ context.Context, cmd Command, _ Options) error {
			launched = cmd
			return nil
		},
	}
	if err := rp.OpenAuthorized(context.Background(), "summary.html", false, relBase, opts); err != nil {
		t.Fatalf("OpenAuthorized with relative baseDir failed: %v", err)
	}
	if len(launched.Args) != 1 || !filepath.IsAbs(launched.Args[0]) {
		t.Fatalf("expected absolute path passed to launcher, got %+v", launched.Args)
	}
	if launched.Args[0] != filePath {
		t.Fatalf("launched path = %q, want %q", launched.Args[0], filePath)
	}

	// P2-2b: Windows UNC and Win32 device paths are rejected before any os.Stat or launcher call.
	for _, badWin := range []string{
		`\\server\share\report.html`,
		`\\?\C:\secret\file.txt`,
		`\\.\PhysicalDrive0`,
		`//server/share/report.html`,
	} {
		if err := ValidatePathForOS(badWin, "windows"); !errors.Is(err, ErrInvalidPath) {
			t.Fatalf("expected ErrInvalidPath for Windows UNC/device path %q, got %v", badWin, err)
		}
		if _, err := OpenFileCommand(badWin, "windows"); !errors.Is(err, ErrInvalidPath) {
			t.Fatalf("OpenFileCommand should reject %q on windows, got %v", badWin, err)
		}
		if _, err := RevealCommand(badWin, "windows"); !errors.Is(err, ErrInvalidPath) {
			t.Fatalf("RevealCommand should reject %q on windows, got %v", badWin, err)
		}
	}
}

func TestMaxRememberedPathsMatchesCentralPolicy(t *testing.T) {
	want := policy.Default().Limits.Library.MaxRememberedPaths
	if maxRememberedPaths != want {
		t.Fatalf("maxRememberedPaths = %d, want %d", maxRememberedPaths, want)
	}
}
