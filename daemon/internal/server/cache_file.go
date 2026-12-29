package server

import (
	"context"
	"crypto/sha256"
	"errors"
	"io"
	"os"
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

// readProbeConfig follows the CLI's config paths, including junctions and
// execute-only parent directories. Unlike viewer grants, this is not an access
// boundary: only the resulting digest is used, and cloud data is never recalled.
func readProbeConfig(path string) ([]byte, bool, error) {
	var raw []byte
	var stable bool
	err := dataless.WithoutMaterialization(func() error {
		resolved, resolveErr := auth.RealPathAllowingMissing(path)
		if resolveErr != nil {
			resolved = path
		}
		info, err := os.Stat(resolved)
		if err != nil {
			return err
		}
		online, err := dataless.IsOnlineOnlyPath(context.Background(), resolved)
		if err != nil {
			return err
		}
		if online {
			return confined.ErrOnlineOnly
		}
		if !info.Mode().IsRegular() && info.Mode()&os.ModeIrregular == 0 {
			return confined.ErrNotRegular
		}
		if info.Size() > maxBundleStateBytes {
			return confined.ErrTooLarge
		}
		f, err := openConfigFile(resolved)
		if err != nil {
			return err
		}
		defer f.Close()
		before, err := confined.FileHandleMeta(f)
		if err != nil {
			return err
		}
		if !before.IsRegular {
			return confined.ErrNotRegular
		}
		if before.IsOnlineOnly {
			return confined.ErrOnlineOnly
		}
		if before.Size > maxBundleStateBytes {
			return confined.ErrTooLarge
		}
		raw, err = io.ReadAll(io.LimitReader(f, maxBundleStateBytes+1))
		if err != nil {
			return err
		}
		if int64(len(raw)) > maxBundleStateBytes {
			return confined.ErrTooLarge
		}
		after, err := confined.FileHandleMeta(f)
		stable = err == nil && stampFromMeta(before) == stampFromMeta(after) && !after.IsOnlineOnly
		return nil
	})
	return raw, stable, err
}

// Online-only or inaccessible paths retain the previous metadata-only cache
// behavior. A readable local config requires a stable content digest.
func contentPathStamp(path string) pathStatStamp {
	return contentPathStampWithReader(path, readProbeConfig)
}

func contentPathStampWithReader(path string, read func(string) ([]byte, bool, error)) pathStatStamp {
	stamp := statPathStamp(path)
	if !stamp.Exists {
		return stamp
	}
	raw, stable, err := read(path)
	if errors.Is(err, confined.ErrOnlineOnly) || errors.Is(err, confined.ErrOutsideRoot) || errors.Is(err, confined.ErrSymlink) || errors.Is(err, os.ErrPermission) {
		return stamp
	}
	if err != nil || !stable {
		stamp.ReadFailure = cacheFileFailure.Add(1)
	} else {
		stamp.Digest = sha256.Sum256(raw)
	}
	return stamp
}
