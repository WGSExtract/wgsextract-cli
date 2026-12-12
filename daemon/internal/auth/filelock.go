package auth

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"
)

const (
	settingsLockPollInterval     = 20 * time.Millisecond
	settingsLockDefaultTimeout   = 60 * time.Second
	settingsLockUnwrittenTimeout = 10 * time.Second
	settingsLockMaxSymlinkHops   = 40
)

var (
	heldLocksMu sync.Mutex
	heldLocks   = make(map[string]struct{})

	ownProcIdentityOnce sync.Once
	ownProcIdentity     *lockProcessIdentity

	machineIDPaths = []string{"/etc/machine-id", "/var/lib/dbus/machine-id"}
)

type lockProcessIdentity struct {
	MachineID    string
	HasMachineID bool
	PIDNamespace string
}

type lockOwnerRecord struct {
	PID          int     `json:"pid"`
	Host         string  `json:"host"`
	Token        string  `json:"token"`
	MachineID    *string `json:"machine_id,omitempty"`
	PIDNamespace *string `json:"pid_namespace,omitempty"`
}

// WithSettingsFileLock runs one read-modify-write of filePath while holding `.<name>.lock`
// beside the canonical target behind any symlinks, matching gui/app/web/src/server/settings-lock.ts
// and src/wgsextract_cli/core/file_lock.py.
func WithSettingsFileLock(filePath string, action func(target string) error) error {
	return WithSettingsFileLockTimeout(filePath, settingsLockDefaultTimeout, action)
}

// WithSettingsFileLockTimeout is like WithSettingsFileLock with an explicit acquisition timeout.
func WithSettingsFileLockTimeout(filePath string, timeout time.Duration, action func(target string) error) error {
	if timeout <= 0 {
		timeout = settingsLockDefaultTimeout
	}
	target, err := RealPathAllowingMissing(filePath)
	if err != nil {
		return err
	}
	dir := filepath.Dir(target)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	lockPath := filepath.Join(dir, "."+filepath.Base(target)+".lock")
	deadline := time.Now().Add(timeout)
	var busySince time.Time
	var record string

	for {
		record, err = newLockRecord()
		if err != nil {
			return err
		}
		created, cerr := createSettingsLock(lockPath, record)
		if cerr == nil {
			if created {
				break
			}
			busySince = time.Time{}
			if rerr := reclaimSettingsLockIfAbandoned(lockPath); rerr != nil {
				return rerr
			}
		} else {
			if busySince.IsZero() {
				busySince = time.Now()
			}
			if !isWindowsBusyErr(cerr) || time.Since(busySince) > 2*time.Second {
				return cerr
			}
		}
		if !time.Now().Before(deadline) {
			return fmt.Errorf("timed out waiting for %s: another WGS Extract window or command is saving this file", lockPath)
		}
		time.Sleep(settingsLockPollInterval)
	}

	defer releaseSettingsLock(lockPath, record)
	return action(target)
}

// RealPathAllowingMissing resolves symlinks as far as the path exists, including dangling
// symlinks at the final component, matching realPathAllowingMissing() in settings-lock.ts.
func RealPathAllowingMissing(filePath string) (string, error) {
	abs, err := filepath.Abs(filePath)
	if err != nil {
		return "", err
	}
	return realPathAllowingMissingDepth(abs, 0)
}

func realPathAllowingMissingDepth(filePath string, links int) (string, error) {
	if resolved, err := filepath.EvalSymlinks(filePath); err == nil {
		return filepath.Abs(resolved)
	} else if !errors.Is(err, os.ErrNotExist) {
		return "", err
	}

	parent := filepath.Dir(filePath)
	if parent == filePath {
		return filePath, nil
	}
	resolvedParent, err := realPathAllowingMissingDepth(parent, links)
	if err != nil {
		return "", err
	}
	candidate := filepath.Join(resolvedParent, filepath.Base(filePath))
	linkTarget, err := os.Readlink(candidate)
	if err != nil {
		// Not a symlink (just a missing leaf file).
		return candidate, nil
	}
	if links >= settingsLockMaxSymlinkHops {
		return "", fmt.Errorf("too many levels of symbolic links: %s", filePath)
	}
	nextTarget := linkTarget
	if !filepath.IsAbs(nextTarget) {
		// Join without premature Clean so `..` after a symlinked dir follows OS semantics.
		nextTarget = filepath.Dir(candidate) + string(os.PathSeparator) + linkTarget
	}
	return realPathAllowingMissingDepth(nextTarget, links+1)
}

func newLockRecord() (string, error) {
	host, _ := os.Hostname()
	var tok [16]byte
	if _, err := rand.Read(tok[:]); err != nil {
		return "", err
	}
	rec := lockOwnerRecord{
		PID:   os.Getpid(),
		Host:  host,
		Token: hex.EncodeToString(tok[:]),
	}
	if id := currentProcessIdentity(); id != nil {
		if id.HasMachineID {
			mid := id.MachineID
			rec.MachineID = &mid
		}
		ns := id.PIDNamespace
		rec.PIDNamespace = &ns
	}
	raw, err := json.Marshal(rec)
	if err != nil {
		return "", err
	}
	return string(raw), nil
}

func currentProcessIdentity() *lockProcessIdentity {
	ownProcIdentityOnce.Do(func() {
		ownProcIdentity = readProcessIdentity()
	})
	return ownProcIdentity
}

func readProcessIdentity() *lockProcessIdentity {
	if runtime.GOOS != "linux" {
		return nil
	}
	bootRaw, err := os.ReadFile("/proc/sys/kernel/random/boot_id")
	if err != nil {
		return nil
	}
	bootID := strings.TrimSpace(string(bootRaw))
	if bootID == "" {
		return nil
	}
	ns, err := os.Readlink("/proc/self/ns/pid")
	if err != nil || ns == "" {
		return nil
	}
	id := &lockProcessIdentity{
		PIDNamespace: bootID + "/" + ns,
	}
	for _, p := range machineIDPaths {
		raw, rerr := os.ReadFile(p)
		if rerr != nil {
			continue
		}
		if trimmed := strings.TrimSpace(string(raw)); trimmed != "" {
			id.MachineID = trimmed
			id.HasMachineID = true
			break
		}
	}
	return id
}

func sameProcessTable(machineID, namespace *string) bool {
	if machineID == nil && namespace == nil {
		return true
	}
	ours := currentProcessIdentity()
	if ours == nil || namespace == nil {
		return false
	}
	if machineID == nil {
		if ours.HasMachineID {
			return false
		}
	} else {
		if !ours.HasMachineID || *machineID != ours.MachineID {
			return false
		}
	}
	if *namespace == ours.PIDNamespace {
		return true
	}
	if machineID == nil {
		return false
	}
	theirBoot, _, hasSlash := strings.Cut(*namespace, "/")
	ourBoot, _, _ := strings.Cut(ours.PIDNamespace, "/")
	return hasSlash && theirBoot != "" && theirBoot != ourBoot
}

func createSettingsLock(lockPath, record string) (bool, error) {
	heldLocksMu.Lock()
	heldLocks[record] = struct{}{}
	heldLocksMu.Unlock()

	created, err := publishSettingsLock(lockPath, record)
	if !created {
		heldLocksMu.Lock()
		delete(heldLocks, record)
		heldLocksMu.Unlock()
	}
	return created, err
}

func publishSettingsLock(lockPath, record string) (bool, error) {
	f, err := os.OpenFile(lockPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if err != nil {
		if errors.Is(err, os.ErrExist) {
			return false, nil
		}
		return false, err
	}
	if _, werr := f.WriteString(record); werr != nil {
		_ = f.Close()
		_ = os.Remove(lockPath)
		return false, werr
	}
	if cerr := f.Close(); cerr != nil {
		_ = os.Remove(lockPath)
		return false, cerr
	}
	got, rerr := os.ReadFile(lockPath)
	if rerr != nil {
		if errors.Is(rerr, os.ErrNotExist) || isWindowsBusyErr(rerr) {
			return false, nil
		}
		return false, rerr
	}
	return string(got) == record, nil
}

func reclaimSettingsLockIfAbandoned(lockPath string) error {
	guard := lockPath + ".reclaim"
	record, err := newLockRecord()
	if err != nil {
		return err
	}
	created, err := createSettingsLock(guard, record)
	if err != nil {
		if isWindowsBusyErr(err) {
			return nil
		}
		return err
	}
	if !created {
		return removeSettingsLockIfAbandoned(guard)
	}
	defer releaseSettingsLock(guard, record)
	return removeSettingsLockIfAbandoned(lockPath)
}

func removeSettingsLockIfAbandoned(lockPath string) error {
	raw, err := os.ReadFile(lockPath)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) || isWindowsBusyErr(err) {
			return nil
		}
		return err
	}
	info, err := os.Stat(lockPath)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) || isWindowsBusyErr(err) {
			return nil
		}
		return err
	}
	record := string(raw)
	exited, known := lockOwnerExited(record)
	if !known {
		exited = time.Since(info.ModTime()) > settingsLockUnwrittenTimeout
	}
	if exited {
		_, _ = removeMatchingSettingsLock(lockPath, record)
	}
	return nil
}

func lockOwnerExited(record string) (exited bool, known bool) {
	var owner struct {
		PID          *int    `json:"pid"`
		Host         *string `json:"host"`
		MachineID    *string `json:"machine_id"`
		PIDNamespace *string `json:"pid_namespace"`
	}
	if err := json.Unmarshal([]byte(record), &owner); err != nil {
		return false, false
	}
	if owner.PID == nil || owner.Host == nil {
		return false, false
	}
	host, _ := os.Hostname()
	if !strings.EqualFold(*owner.Host, host) {
		return false, true
	}
	if !sameProcessTable(owner.MachineID, owner.PIDNamespace) {
		return false, true
	}
	if *owner.PID == os.Getpid() {
		heldLocksMu.Lock()
		_, stillHeld := heldLocks[record]
		heldLocksMu.Unlock()
		return !stillHeld, true
	}
	alive, checkKnown := lockProcessAlive(*owner.PID)
	if !checkKnown {
		return false, true
	}
	return !alive, true
}

func removeMatchingSettingsLock(lockPath, record string) (bool, error) {
	raw, err := os.ReadFile(lockPath)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return true, nil
		}
		if isWindowsBusyErr(err) {
			return false, nil
		}
		return false, err
	}
	if string(raw) == record {
		if rerr := os.Remove(lockPath); rerr != nil {
			if errors.Is(rerr, os.ErrNotExist) {
				return true, nil
			}
			if isWindowsBusyErr(rerr) {
				return false, nil
			}
			return false, rerr
		}
	}
	return true, nil
}

func releaseSettingsLock(lockPath, record string) {
	defer func() {
		heldLocksMu.Lock()
		delete(heldLocks, record)
		heldLocksMu.Unlock()
	}()
	for attempt := 0; attempt < 100; attempt++ {
		if removed, err := removeMatchingSettingsLock(lockPath, record); err == nil && removed {
			return
		}
		time.Sleep(settingsLockPollInterval)
	}
}
