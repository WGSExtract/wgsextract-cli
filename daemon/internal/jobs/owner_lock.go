package jobs

import (
	"errors"
	"fmt"
	"os"
	"sync"
)

const ownerGuardFilename = "owner.guard"

type ownerLock struct {
	file *os.File
	once sync.Once
}

// acquireOwnerLock claims exclusive kernel-enforced ownership of dir via <dir>/owner.guard,
// matching exclusive_lock(directory / "owner") in src/wgsextract_cli/server/jobs.py and
// src/wgsextract_cli/core/file_lock.py. The guard inode is never unlinked so concurrent
// Python and Go owners always synchronize on the same kernel lock.
func acquireOwnerLock(dir string) (*ownerLock, error) {
	root, err := openConfinedJobsRoot(dir)
	if err != nil {
		return nil, err
	}
	defer root.Close()

	f, _, err := openRegularInRoot(root, ownerGuardFilename, os.O_CREATE|os.O_EXCL|os.O_RDWR, privateFileMode)
	if err != nil {
		if !errors.Is(err, os.ErrExist) {
			return nil, err
		}
		f, _, err = openRegularInRoot(root, ownerGuardFilename, os.O_RDWR, privateFileMode)
		if err != nil {
			return nil, err
		}
	}

	acquired, lockErr := tryKernelLock(f)
	if lockErr != nil {
		_ = f.Close()
		return nil, lockErr
	}
	if !acquired {
		_ = f.Close()
		return nil, fmt.Errorf("another wgsextract server is using %s; stop it first", dir)
	}
	return &ownerLock{file: f}, nil
}

func (l *ownerLock) Release() {
	if l == nil {
		return
	}
	l.once.Do(func() {
		if l.file != nil {
			_ = unlockKernelLock(l.file)
			_ = l.file.Close()
			l.file = nil
		}
	})
}
