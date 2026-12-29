package server

import (
	"crypto/sha256"
	"errors"
	"io"
	"path/filepath"
	"sync/atomic"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

// readCacheFile reads only bounded local bytes from the same confined
// handle whose metadata is checked before and after the read.
func readCacheFile(root, name string, limit int64, afterRead func()) ([]byte, confined.FileMeta, bool, error) {
	var raw []byte
	var meta confined.FileMeta
	var stable bool
	err := dataless.WithoutMaterialization(func() error {
		f, m, err := confined.OpenRegularInDirNoFollow(root, name, false)
		if err != nil {
			return err
		}
		defer f.Close()
		if m.IsOnlineOnly {
			return confined.ErrOnlineOnly
		}
		if m.Size > limit {
			return confined.ErrTooLarge
		}
		raw, err = io.ReadAll(io.LimitReader(f, limit+1))
		if err != nil {
			return err
		}
		if int64(len(raw)) > limit {
			return confined.ErrTooLarge
		}
		meta = m
		if afterRead != nil {
			afterRead()
		}
		after, err := confined.FileHandleMeta(f)
		stable = err == nil && stampFromMeta(after) == stampFromMeta(m) && !after.IsOnlineOnly
		return nil
	})
	return raw, meta, stable, err
}

var cacheFileFailure atomic.Uint64

// contentPathStamp hashes local configuration bytes. Symlinks are resolved
// without recalling cloud data. Online-only files and unsupported confined
// volumes retain the metadata-only cache behavior; they must not be hydrated.
func contentPathStamp(path string) pathStatStamp {
	stamp := statPathStamp(path)
	if !stamp.Exists {
		return stamp
	}
	var resolved string
	err := dataless.WithoutMaterialization(func() error {
		var err error
		resolved, err = auth.RealPathAllowingMissing(path)
		return err
	})
	if err != nil {
		stamp.ReadFailure = cacheFileFailure.Add(1)
		return stamp
	}
	raw, _, stable, err := readCacheFile(filepath.Dir(resolved), filepath.Base(resolved), maxBundleStateBytes, nil)
	if errors.Is(err, confined.ErrOnlineOnly) || errors.Is(err, confined.ErrOutsideRoot) {
		return stamp
	}
	if err != nil || !stable {
		stamp.ReadFailure = cacheFileFailure.Add(1)
	} else {
		stamp.Digest = sha256.Sum256(raw)
	}
	return stamp
}
