package library

import (
	"context"
	"path/filepath"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// LibraryDisk matches LibraryDisk in src/wgsextract_cli/server/transport.py.
type LibraryDisk struct {
	ID                 string `json:"id"`
	Name               string `json:"name"`
	FreeBytes          int64  `json:"free_bytes"`
	TotalBytes         int64  `json:"total_bytes"`
	ReservedBytes      *int64 `json:"reserved_bytes"`
	KnownReservedBytes int64  `json:"known_reserved_bytes"`
	UnestimatedJobs    int    `json:"unestimated_jobs"`
}

// LibraryDisks matches LibraryDisks in src/wgsextract_cli/server/transport.py.
type LibraryDisks struct {
	Disks []LibraryDisk `json:"disks"`
}

// DiskReservation holds optional active-job disk reservation totals for /v1/disks.
type DiskReservation struct {
	KnownBytes      int64
	UnestimatedJobs int
}

type volumeUsage struct {
	VolumeKey  string
	FreeBytes  int64
	TotalBytes int64
}

// ListDisks returns deduplicated local disk free/total space across allowed roots,
// never following symlinks or network paths, matching library.py:list_disks().
func (s *Service) ListDisks(ctx context.Context, unspecified DiskReservation) (*LibraryDisks, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	s.policyMu.RLock()
	defer s.policyMu.RUnlock()

	opts, _ := s.snapshotConfigWithGen()

	disks := make([]LibraryDisk, 0, len(opts.AllowedRoots))
	seenVols := make(map[string]struct{}, len(opts.AllowedRoots))
	seenRoots := make(map[string]struct{}, len(opts.AllowedRoots))
	lookup := newPlatformVolumeLookup()

	for _, raw := range opts.AllowedRoots {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		root := normalizeConfiguredPath(raw)
		if root == "" || IsNetworkPath(root) {
			continue
		}
		if _, dup := seenRoots[root]; dup {
			continue
		}
		seenRoots[root] = struct{}{}

		// Verify the root exists as a real non-symlink local directory and keep the pinned
		// handle open while probing disk usage so a concurrent replacement cannot redirect the probe.
		dirFD, err := confined.OpenDirNoFollow(root)
		if err != nil {
			continue
		}
		meta, merr := confined.FileHandleMeta(dirFD)
		if merr != nil || !meta.IsDir {
			_ = dirFD.Close()
			continue
		}

		usage, uerr := lookup.usage(dirFD, filepath.Clean(root), meta)
		_ = dirFD.Close()
		if uerr != nil || usage.VolumeKey == "" {
			continue
		}
		if _, dup := seenVols[usage.VolumeKey]; dup {
			continue
		}
		seenVols[usage.VolumeKey] = struct{}{}

		var reserved *int64
		if unspecified.UnestimatedJobs == 0 {
			v := unspecified.KnownBytes
			reserved = &v
		}
		disks = append(disks, LibraryDisk{
			ID:                 PathID(root),
			Name:               root,
			FreeBytes:          usage.FreeBytes,
			TotalBytes:         usage.TotalBytes,
			ReservedBytes:      reserved,
			KnownReservedBytes: unspecified.KnownBytes,
			UnestimatedJobs:    unspecified.UnestimatedJobs,
		})
	}

	return &LibraryDisks{Disks: disks}, nil
}
