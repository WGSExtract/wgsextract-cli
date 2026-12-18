package jobs

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
)

var admissionLeaseRe = regexp.MustCompile(`^(job|remove)-([1-9]\d*)-(\d+)-[a-f0-9]+$`)

type processStartStatus int

const (
	processStartOK processStartStatus = iota
	processStartMissing
	processStartAccessDenied
)

// AdmissionLease represents a cross-server job-activity lease compatible with
// src/wgsextract_cli/server/job_admission.py.
type AdmissionLease struct {
	name       string
	markerPath string
	once       sync.Once
}

// Name returns the published server-activity marker filename.
func (l *AdmissionLease) Name() string {
	if l == nil {
		return ""
	}
	return l.name
}

// Release removes the server-activity marker file. Safe to call multiple times or on nil.
func (l *AdmissionLease) Release() {
	if l == nil {
		return
	}
	l.once.Do(func() {
		if l.markerPath != "" {
			_ = os.Remove(l.markerPath)
		}
	})
}

// UserStateDir returns the per-user wgsextract state directory matching
// platformdirs.user_state_path("wgsextract", appauthor=False).
func UserStateDir() string {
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
		return filepath.Join(base, "wgsextract")
	case "darwin":
		if home == "" {
			return ""
		}
		return filepath.Join(home, "Library", "Application Support", "wgsextract")
	default:
		base := strings.TrimSpace(os.Getenv("XDG_STATE_HOME"))
		if base == "" || !filepath.IsAbs(base) {
			if home == "" {
				return ""
			}
			base = filepath.Join(home, ".local", "state")
		}
		return filepath.Join(base, "wgsextract")
	}
}

// DefaultServerActivityDir returns the shared cross-server job-admission directory.
func DefaultServerActivityDir() string {
	stateDir := UserStateDir()
	if stateDir == "" {
		return ""
	}
	return filepath.Join(stateDir, "server-activity")
}

// AcquireJobAdmission reserves a cross-server job-activity lease in DefaultServerActivityDir().
func AcquireJobAdmission(exclusive bool) (*AdmissionLease, error) {
	return AcquireJobAdmissionInDir(DefaultServerActivityDir(), exclusive)
}

// AcquireJobAdmissionInDir reserves a cross-server job-activity lease in dir, matching
// job_admission() in src/wgsextract_cli/server/job_admission.py.
func AcquireJobAdmissionInDir(dir string, exclusive bool) (*AdmissionLease, error) {
	return acquireJobAdmissionInDir(dir, exclusive, os.OpenFile)
}

func acquireJobAdmissionInDir(dir string, exclusive bool, openFile func(string, int, os.FileMode) (*os.File, error)) (*AdmissionLease, error) {
	if strings.TrimSpace(dir) == "" {
		return nil, &RequestError{
			Status:  http.StatusServiceUnavailable,
			Code:    "busy",
			Message: "Could not reserve server job activity.",
		}
	}
	pid := os.Getpid()
	startUS, status := processStartMicros(pid)
	if status != processStartOK {
		return nil, &RequestError{
			Status:  http.StatusServiceUnavailable,
			Code:    "busy",
			Message: "Could not reserve server job activity.",
		}
	}
	var rnd [8]byte
	if _, err := rand.Read(rnd[:]); err != nil {
		return nil, &RequestError{
			Status:  http.StatusServiceUnavailable,
			Code:    "busy",
			Message: "Could not reserve server job activity.",
		}
	}
	kind := "job"
	if exclusive {
		kind = "remove"
	}
	name := fmt.Sprintf("%s-%d-%d-%s", kind, pid, startUS, hex.EncodeToString(rnd[:]))
	markerPath := filepath.Join(dir, name)
	for attempt := 0; ; attempt++ {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			return nil, &RequestError{
				Status:  http.StatusServiceUnavailable,
				Code:    "busy",
				Message: "Could not reserve server job activity.",
			}
		}
		f, err := openFile(markerPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
		if attempt == 0 && errors.Is(err, os.ErrNotExist) {
			// Desktop shutdown can remove the empty directory after MkdirAll.
			continue
		}
		if err != nil {
			return nil, &RequestError{
				Status:  http.StatusServiceUnavailable,
				Code:    "busy",
				Message: "Could not reserve server job activity.",
			}
		}
		_ = f.Close()
		break
	}

	lease := &AdmissionLease{
		name:       name,
		markerPath: markerPath,
	}

	// Publish before checking, matching job_admission.py.
	entries, err := os.ReadDir(dir)
	if err != nil {
		lease.Release()
		return nil, &RequestError{
			Status:  http.StatusServiceUnavailable,
			Code:    "busy",
			Message: "Could not check server job activity.",
		}
	}
	for _, entry := range entries {
		otherName := entry.Name()
		if otherName == name {
			continue
		}
		m := admissionLeaseRe.FindStringSubmatch(otherName)
		if m == nil {
			continue
		}
		if !exclusive && m[1] != "remove" {
			continue
		}
		otherPID, perr := strconv.Atoi(m[2])
		otherStart, serr := strconv.ParseInt(m[3], 10, 64)
		if perr != nil || serr != nil || otherPID <= 0 {
			continue
		}
		otherPath := filepath.Join(dir, otherName)
		gotStart, st := processStartMicros(otherPID)
		alive := false
		switch st {
		case processStartOK:
			alive = gotStart == otherStart
		case processStartAccessDenied:
			alive = true
		case processStartMissing:
			alive = false
		}
		if alive {
			if _, statErr := os.Stat(otherPath); statErr == nil {
				lease.Release()
				return nil, &RequestError{
					Status:  http.StatusConflict,
					Code:    "in_use",
					Message: "Guarded removal requires all local job servers to be idle.",
				}
			}
		} else {
			_ = os.Remove(otherPath)
		}
	}

	return lease, nil
}
