package jobs

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

type ownerLockRecord struct {
	PID   int    `json:"pid"`
	Host  string `json:"host"`
	Token string `json:"token"`
}

var (
	heldOwnerLocksMu sync.Mutex
	heldOwnerLocks   = make(map[string]struct{})
)

type ownerLock struct {
	path   string
	record string
	once   sync.Once
}

// acquireOwnerLock claims exclusive ownership of dir via <dir>/.owner.lock, reclaiming
// stale locks left behind by crashed processes on the same host.
func acquireOwnerLock(dir string) (*ownerLock, error) {
	if err := os.MkdirAll(dir, privateDirMode); err != nil {
		return nil, err
	}
	lockPath := filepath.Join(dir, ".owner.lock")
	host, _ := os.Hostname()
	var tok [16]byte
	if _, err := rand.Read(tok[:]); err != nil {
		return nil, err
	}
	raw, err := json.Marshal(ownerLockRecord{
		PID:   os.Getpid(),
		Host:  host,
		Token: hex.EncodeToString(tok[:]),
	})
	if err != nil {
		return nil, err
	}
	rec := string(raw)

	for attempt := 0; attempt < 2; attempt++ {
		f, err := os.OpenFile(lockPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, privateFileMode)
		if err == nil {
			_, werr := f.WriteString(rec)
			cerr := f.Close()
			if werr != nil || cerr != nil {
				_ = os.Remove(lockPath)
				if werr != nil {
					return nil, werr
				}
				return nil, cerr
			}
			heldOwnerLocksMu.Lock()
			heldOwnerLocks[rec] = struct{}{}
			heldOwnerLocksMu.Unlock()
			return &ownerLock{path: lockPath, record: rec}, nil
		}
		if !errors.Is(err, os.ErrExist) {
			return nil, err
		}
		if !reclaimStaleOwnerLock(lockPath, host) {
			return nil, fmt.Errorf("another wgsextract server is using %s; stop it first", dir)
		}
	}
	return nil, fmt.Errorf("another wgsextract server is using %s; stop it first", dir)
}

func reclaimStaleOwnerLock(lockPath, currentHost string) bool {
	raw, err := os.ReadFile(lockPath)
	if err != nil {
		return errors.Is(err, os.ErrNotExist)
	}
	var existing ownerLockRecord
	if err := json.Unmarshal(raw, &existing); err != nil {
		return false
	}
	if !strings.EqualFold(existing.Host, currentHost) {
		return false
	}
	if existing.PID == os.Getpid() {
		heldOwnerLocksMu.Lock()
		_, held := heldOwnerLocks[string(raw)]
		heldOwnerLocksMu.Unlock()
		if held {
			return false
		}
	} else {
		alive, known := isPIDAlive(existing.PID)
		if !known || alive {
			return false
		}
	}
	// Remove only if content still matches what we inspected.
	cur, rerr := os.ReadFile(lockPath)
	if rerr != nil {
		return errors.Is(rerr, os.ErrNotExist)
	}
	if string(cur) != string(raw) {
		return false
	}
	return os.Remove(lockPath) == nil
}

func (l *ownerLock) Release() {
	if l == nil {
		return
	}
	l.once.Do(func() {
		defer func() {
			heldOwnerLocksMu.Lock()
			delete(heldOwnerLocks, l.record)
			heldOwnerLocksMu.Unlock()
		}()
		cur, err := os.ReadFile(l.path)
		if err == nil && string(cur) == l.record {
			_ = os.Remove(l.path)
		}
	})
}
