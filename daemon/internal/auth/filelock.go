package auth

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	settingsLockPollInterval     = 20 * time.Millisecond
	settingsLockDefaultTimeout   = 60 * time.Second
	settingsLockUnwrittenTimeout = 10 * time.Second
	settingsLockMaxSymlinkHops   = 40
	maxConfinedLockRecordBytes   = 8192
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
// beside the canonical target behind any symlinks (shared lock protocol with
// src/wgsextract_cli/core/file_lock.py).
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
// symlinks at the final component.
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

// WithConfinedFileLock runs action while holding `.<baseName>.lock` directly inside the
// already-verified no-follow directory handle dirFD. Unlike WithSettingsFileLock, it never
// resolves symlinks, never calls MkdirAll, never blocks on FIFOs, never hydrates cloud
// placeholders, and strictly bounds all lock/reclaim file reads.
func WithConfinedFileLock(
	ctx context.Context,
	dirFD *os.File,
	baseName string,
	isOnlineOnly func(context.Context, string) (bool, error),
	action func() error,
) error {
	return WithConfinedFileLockTimeout(ctx, dirFD, baseName, settingsLockDefaultTimeout, isOnlineOnly, action)
}

// WithConfinedFileLockTimeout is like WithConfinedFileLock with an explicit acquisition timeout.
func WithConfinedFileLockTimeout(
	ctx context.Context,
	dirFD *os.File,
	baseName string,
	timeout time.Duration,
	isOnlineOnly func(context.Context, string) (bool, error),
	action func() error,
) error {
	release, err := AcquireConfinedFileLock(ctx, dirFD, baseName, timeout, isOnlineOnly)
	if err != nil {
		return err
	}
	defer release()
	return action()
}

// AcquireConfinedFileLock permits a transaction to acquire multiple locks in
// path order. Call the returned release function before closing dirFD.
func AcquireConfinedFileLock(ctx context.Context, dirFD *os.File, baseName string, timeout time.Duration, isOnlineOnly func(context.Context, string) (bool, error)) (func(), error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if dirFD == nil || baseName == "" || baseName == "." || baseName == ".." || strings.ContainsAny(baseName, "/\\\x00") {
		return nil, confined.ErrOutsideRoot
	}
	if timeout <= 0 {
		timeout = settingsLockDefaultTimeout
	}
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}

	lockName := "." + baseName + ".lock"
	deadline := time.Now().Add(timeout)
	var busySince time.Time
	var record string
	var err error

	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		record, err = newLockRecord()
		if err != nil {
			return nil, err
		}
		created, cerr := createConfinedLock(ctx, dirFD, lockName, record, isOnlineOnly)
		if cerr == nil {
			if created {
				break
			}
			busySince = time.Time{}
			if rerr := reclaimConfinedLockIfAbandoned(ctx, dirFD, lockName, isOnlineOnly); rerr != nil {
				return nil, rerr
			}
		} else {
			if busySince.IsZero() {
				busySince = time.Now()
			}
			if !isWindowsBusyErr(cerr) || time.Since(busySince) > 2*time.Second {
				return nil, cerr
			}
		}
		if !time.Now().Before(deadline) {
			return nil, fmt.Errorf("timed out waiting for %s: another WGS Extract window or command is saving this file", filepath.Join(dirFD.Name(), lockName))
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(settingsLockPollInterval):
		}
	}

	return func() { releaseConfinedLock(dirFD, lockName, record, isOnlineOnly) }, nil
}

func readBoundedLockChildNoFollow(
	ctx context.Context,
	dirFD *os.File,
	name string,
	isOnlineOnly func(context.Context, string) (bool, error),
) ([]byte, confined.FileMeta, bool, error) {
	meta, serr := confined.StatChildNoFollow(dirFD, name)
	if serr != nil {
		if errors.Is(serr, os.ErrNotExist) {
			return nil, confined.FileMeta{}, false, nil
		}
		return nil, confined.FileMeta{}, false, serr
	}
	if meta.IsSymlink {
		return nil, meta, true, confined.ErrSymlink
	}
	if !meta.IsRegular {
		return nil, meta, true, confined.ErrNotRegular
	}
	if meta.IsOnlineOnly {
		return nil, meta, true, confined.ErrOnlineOnly
	}
	if isOnlineOnly != nil {
		if online, oerr := isOnlineOnly(ctx, filepath.Join(dirFD.Name(), name)); oerr != nil || online {
			return nil, meta, true, confined.ErrOnlineOnly
		}
	}
	if meta.Size > maxConfinedLockRecordBytes {
		return nil, meta, true, confined.ErrTooLarge
	}

	var raw []byte
	var handleMeta confined.FileMeta
	rerr := dataless.WithoutMaterialization(func() error {
		f, oerr := confined.OpenChildFileNoFollow(dirFD, name, false)
		if oerr != nil {
			return oerr
		}
		defer f.Close()
		fmeta, merr := confined.FileHandleMeta(f)
		if merr != nil {
			return merr
		}
		if !fmeta.IsRegular {
			return confined.ErrNotRegular
		}
		if fmeta.IsOnlineOnly {
			return confined.ErrOnlineOnly
		}
		if fmeta.Size > maxConfinedLockRecordBytes {
			return confined.ErrTooLarge
		}
		b, readErr := io.ReadAll(io.LimitReader(f, maxConfinedLockRecordBytes+1))
		if readErr != nil {
			return readErr
		}
		if int64(len(b)) > maxConfinedLockRecordBytes {
			return confined.ErrTooLarge
		}
		raw = b
		handleMeta = fmeta
		return nil
	})
	if rerr != nil {
		if errors.Is(rerr, os.ErrNotExist) {
			return nil, confined.FileMeta{}, false, nil
		}
		return nil, meta, true, rerr
	}
	return raw, handleMeta, true, nil
}

func createConfinedLock(
	ctx context.Context,
	dirFD *os.File,
	lockName, record string,
	isOnlineOnly func(context.Context, string) (bool, error),
) (bool, error) {
	heldLocksMu.Lock()
	heldLocks[record] = struct{}{}
	heldLocksMu.Unlock()

	created, err := publishConfinedLock(ctx, dirFD, lockName, record, isOnlineOnly)
	if !created {
		heldLocksMu.Lock()
		delete(heldLocks, record)
		heldLocksMu.Unlock()
	}
	return created, err
}

func publishConfinedLock(
	ctx context.Context,
	dirFD *os.File,
	lockName, record string,
	isOnlineOnly func(context.Context, string) (bool, error),
) (bool, error) {
	f, err := confined.CreateChildFileExclusiveNoFollow(dirFD, lockName, 0o600)
	if err != nil {
		if errors.Is(err, os.ErrExist) {
			return false, nil
		}
		return false, err
	}
	if _, werr := f.WriteString(record); werr != nil {
		_ = f.Close()
		_ = confined.UnlinkChildNoFollow(dirFD, lockName)
		return false, werr
	}
	if cerr := f.Close(); cerr != nil {
		_ = confined.UnlinkChildNoFollow(dirFD, lockName)
		return false, cerr
	}
	got, _, exists, rerr := readBoundedLockChildNoFollow(ctx, dirFD, lockName, isOnlineOnly)
	if rerr != nil {
		if isWindowsBusyErr(rerr) {
			return false, nil
		}
		return false, rerr
	}
	if !exists {
		return false, nil
	}
	return string(got) == record, nil
}

func reclaimConfinedLockIfAbandoned(
	ctx context.Context,
	dirFD *os.File,
	lockName string,
	isOnlineOnly func(context.Context, string) (bool, error),
) error {
	guardName := lockName + ".reclaim"
	record, err := newLockRecord()
	if err != nil {
		return err
	}
	created, err := createConfinedLock(ctx, dirFD, guardName, record, isOnlineOnly)
	if err != nil {
		if isWindowsBusyErr(err) {
			return nil
		}
		return err
	}
	if !created {
		return removeConfinedLockIfAbandoned(ctx, dirFD, guardName, isOnlineOnly)
	}
	defer releaseConfinedLock(dirFD, guardName, record, isOnlineOnly)
	return removeConfinedLockIfAbandoned(ctx, dirFD, lockName, isOnlineOnly)
}

func removeConfinedLockIfAbandoned(
	ctx context.Context,
	dirFD *os.File,
	lockName string,
	isOnlineOnly func(context.Context, string) (bool, error),
) error {
	raw, meta, exists, err := readBoundedLockChildNoFollow(ctx, dirFD, lockName, isOnlineOnly)
	if err != nil {
		if isWindowsBusyErr(err) {
			return nil
		}
		return err
	}
	if !exists {
		return nil
	}
	record := string(raw)
	exited, known := lockOwnerExited(record)
	if !known {
		exited = time.Since(time.Unix(0, meta.MtimeNs)) > settingsLockUnwrittenTimeout
	}
	if exited {
		_, _ = removeMatchingConfinedLock(ctx, dirFD, lockName, record, isOnlineOnly)
	}
	return nil
}

func removeMatchingConfinedLock(
	ctx context.Context,
	dirFD *os.File,
	lockName, record string,
	isOnlineOnly func(context.Context, string) (bool, error),
) (bool, error) {
	raw, _, exists, err := readBoundedLockChildNoFollow(ctx, dirFD, lockName, isOnlineOnly)
	if err != nil {
		if isWindowsBusyErr(err) {
			return false, nil
		}
		return false, err
	}
	if !exists {
		return true, nil
	}
	if string(raw) == record {
		if rerr := confined.UnlinkChildNoFollow(dirFD, lockName); rerr != nil {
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

func releaseConfinedLock(
	dirFD *os.File,
	lockName, record string,
	isOnlineOnly func(context.Context, string) (bool, error),
) {
	defer func() {
		heldLocksMu.Lock()
		delete(heldLocks, record)
		heldLocksMu.Unlock()
	}()
	releaseCtx := context.Background()
	for attempt := 0; attempt < 100; attempt++ {
		if removed, err := removeMatchingConfinedLock(releaseCtx, dirFD, lockName, record, isOnlineOnly); err == nil && removed {
			return
		}
		time.Sleep(settingsLockPollInterval)
	}
}
