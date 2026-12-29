package server

import (
	"crypto/sha256"
	"io"
	"path/filepath"
	"sync/atomic"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

// readCacheFile reads only bounded local bytes from the same confined
// handle whose metadata is checked before and after the read.
func readCacheFile(root, name string, limit int64) ([]byte, confined.FileMeta, error) {
	var raw []byte
	var meta confined.FileMeta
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
		after, err := confined.FileHandleMeta(f)
		if err != nil {
			return err
		}
		if stampFromMeta(after) != stampFromMeta(m) || after.IsOnlineOnly {
			return confined.ErrFileBusy
		}
		meta = m
		return nil
	})
	return raw, meta, err
}

var cacheFileFailure atomic.Uint64

// contentPathStamp supplements probe keys for small config/activation files.
// Unreadable, online-only or oversized files get a unique miss, never a cached
// success based solely on metadata. Missing paths retain their stable stamp.
func contentPathStamp(path string) pathStatStamp {
	stamp := statPathStamp(path)
	if !stamp.Exists {
		return stamp
	}
	raw, _, err := readCacheFile(filepath.Dir(path), filepath.Base(path), maxBundleStateBytes)
	if err != nil {
		stamp.ReadFailure = cacheFileFailure.Add(1)
	} else {
		stamp.Digest = sha256.Sum256(raw)
	}
	return stamp
}
