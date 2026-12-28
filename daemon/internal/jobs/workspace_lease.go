package jobs

import (
	"crypto/rand"
	"errors"
	"fmt"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
)

var workspaceMarkerRe = regexp.MustCompile(`^(use|move)-([1-9]\d*)-[a-f0-9-]+$`)

// WorkspaceLease represents an active workspace-activity lease compatible with
// src/wgsextract_cli/core/workspace_activity.py.
// When desktop data dir does not exist (CLI-only install), Name is empty and
// WorkerRequest.WorkspaceLease encodes as JSON null.
type WorkspaceLease struct {
	name       string
	markerPath string
	once       sync.Once
}

// Name returns the lease marker filename (e.g. "use-1234-<uuid>"), or "" if no desktop
// workspace-activity directory existed at acquisition time.
func (l *WorkspaceLease) Name() string {
	if l == nil {
		return ""
	}
	return l.name
}

// NamePtr returns a pointer to the marker filename, or nil when absent so JSON encodes as null.
func (l *WorkspaceLease) NamePtr() *string {
	if l == nil || l.name == "" {
		return nil
	}
	s := l.name
	return &s
}

// Release removes the workspace-activity marker file. Safe to call multiple times or on nil.
func (l *WorkspaceLease) Release() {
	if l == nil {
		return
	}
	l.once.Do(func() {
		if l.markerPath != "" {
			_ = os.Remove(l.markerPath)
		}
	})
}

// StandardDesktopDataDir returns the fixed per-user desktop application data directory
// matching _standard_desktop_data_dir() in src/wgsextract_cli/core/workspace_activity.py.
func StandardDesktopDataDir() string {
	home, _ := os.UserHomeDir()
	switch runtime.GOOS {
	case "windows":
		base := strings.TrimSpace(os.Getenv("LOCALAPPDATA"))
		if base == "" && home != "" {
			base = filepath.Join(home, "AppData", "Local")
		}
		if base == "" {
			return ""
		}
		return filepath.Join(base, "WGSExtract-gui")
	case "darwin":
		if home == "" {
			return ""
		}
		return filepath.Join(home, "Library", "Application Support", "WGSExtract-gui")
	default:
		base := strings.TrimSpace(os.Getenv("XDG_DATA_HOME"))
		if base == "" || !filepath.IsAbs(base) {
			if home == "" {
				return ""
			}
			base = filepath.Join(home, ".local", "share")
		}
		return filepath.Join(base, "WGSExtract-gui")
	}
}

// HoldWorkspace acquires a workspace-activity lease in the standard desktop data directory.
func HoldWorkspace() (*WorkspaceLease, error) {
	return HoldWorkspaceInDir(StandardDesktopDataDir())
}

// HoldWorkspaceInDir acquires a workspace-activity lease under <desktopDataDir>/workspace-activity.
// Matches hold_workspace() in src/wgsextract_cli/core/workspace_activity.py:
//   - If desktopDataDir does not exist, returns an empty no-op lease without creating desktopDataDir.
//   - Publishes use-<pid>-<uuid4> before scanning for active move-* markers.
//   - Cleans up stale dead-PID markers and refuses with 409 if an active move-* marker is present.
func HoldWorkspaceInDir(desktopDataDir string) (*WorkspaceLease, error) {
	if strings.TrimSpace(desktopDataDir) == "" {
		return &WorkspaceLease{}, nil
	}
	dir := filepath.Join(desktopDataDir, "workspace-activity")
	if err := os.Mkdir(dir, 0o700); err != nil {
		if errors.Is(err, os.ErrNotExist) {
			// CLI-only install without the desktop app's data folder: no mover can run,
			// and we must not create the app's folder.
			return &WorkspaceLease{}, nil
		}
		if !errors.Is(err, os.ErrExist) {
			return nil, &RequestError{
				Status:  http.StatusServiceUnavailable,
				Code:    "busy",
				Message: "Could not reserve workspace activity.",
			}
		}
	}

	uuidStr, err := randomUUIDv4()
	if err != nil {
		return nil, &RequestError{
			Status:  http.StatusInternalServerError,
			Code:    "internal",
			Message: "Could not allocate workspace lease identifier.",
		}
	}
	name := fmt.Sprintf("use-%d-%s", os.Getpid(), uuidStr)
	markerPath := filepath.Join(dir, name)
	f, err := os.OpenFile(markerPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if err != nil {
		return nil, &RequestError{
			Status:  http.StatusServiceUnavailable,
			Code:    "busy",
			Message: "Could not publish workspace activity lease.",
		}
	}
	_ = f.Close()

	lease := &WorkspaceLease{
		name:       name,
		markerPath: markerPath,
	}

	entries, err := os.ReadDir(dir)
	if err != nil {
		lease.Release()
		return nil, &RequestError{
			Status:  http.StatusServiceUnavailable,
			Code:    "busy",
			Message: "Could not check workspace activity.",
		}
	}
	for _, entry := range entries {
		otherName := entry.Name()
		if otherName == name {
			continue
		}
		m := workspaceMarkerRe.FindStringSubmatch(otherName)
		if m == nil {
			continue
		}
		pid, perr := strconv.Atoi(m[2])
		if perr != nil || pid <= 0 || (runtime.GOOS == "windows" && uint64(pid) > math.MaxUint32) {
			continue
		}
		otherPath := filepath.Join(dir, otherName)
		if !pidExists(pid) {
			_ = os.Remove(otherPath)
			continue
		}
		if m[1] == "move" {
			lease.Release()
			return nil, &RequestError{
				Status:  http.StatusConflict,
				Code:    "workspace_moving",
				Message: "The workspace is being moved. Try again when the move has finished.",
			}
		}
	}

	return lease, nil
}

func randomUUIDv4() (string, error) {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	return fmt.Sprintf("%08x-%04x-%04x-%04x-%012x",
		b[0:4], b[4:6], b[6:8], b[8:10], b[10:16]), nil
}
