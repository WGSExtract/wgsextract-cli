package library

import (
	"context"
	"errors"
	"maps"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// Service policy and scan locks are outermost. Acquire registry and
// participating catalog locks in PathKey order through persistence.
type removalLocks map[string]*os.File

func (locks removalLocks) withFileLock(ctx context.Context, dir *os.File, name string, online func(context.Context, string) (bool, error), action func() error) error {
	if locks == nil {
		return auth.WithConfinedFileLock(ctx, dir, name, online, action)
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if err := locks.checkParent(dir, name); err != nil {
		return err
	}
	return action()
}

func (locks removalLocks) checkParent(dir *os.File, name string) error {
	held := locks[PathKey(filepath.Join(dir.Name(), name))]
	if held == nil {
		return errLibraryChanged("")
	}
	if err := confined.VerifySameDirectory(held, dir); err != nil {
		return errLibraryChanged("")
	}
	return nil
}

func checkRemovalTarget(ctx context.Context, dir *os.File, name string, expected *FileStamp, online func(context.Context, string) (bool, error)) error {
	meta, err := confined.StatChildNoFollow(dir, name)
	if errors.Is(err, os.ErrNotExist) && expected == nil {
		return nil
	}
	if err != nil || expected == nil || meta.IsSymlink || !meta.IsRegular || !meta.SameObject(expected.metaIdentity()) || stampFromMeta(meta) != *expected {
		return errLibraryChanged("")
	}
	if meta.IsOnlineOnly {
		return errProvenanceIncomplete(true)
	}
	if onlineOnly, err := online(ctx, filepath.Join(dir.Name(), name)); err != nil || onlineOnly {
		return errProvenanceIncomplete(true)
	}
	// The online check can block. Never approve a replacement made meanwhile.
	current, err := confined.StatChildNoFollow(dir, name)
	if err != nil || current.IsOnlineOnly || !current.IsRegular || current.IsSymlink || stampFromMeta(current) != *expected {
		return errLibraryChanged("")
	}
	return nil
}

// Discovery does not authorize deletion. Rebuild the inventory with all its
// participants locked. Refuse a changed lock set rather than acquiring out of order.
func (s *Service) lockRemoval(ctx context.Context, discovery *mutationInventory, ids []string, reviewedPersonID string, removePerson bool) (*mutationInventory, func(), error) {
	if err := destructiveRemovalBlocker(discovery.lib.Truncated, discovery.provenanceIncomplete, discovery.provenanceOnlineOnly); err != nil {
		return nil, nil, err
	}
	targets, err := discovery.removalTargets(ctx, ids, reviewedPersonID, removePerson)
	if err != nil {
		return nil, nil, err
	}
	locks := removalLocks{}
	// PathKey preserves case on macOS, where the volume may or may not.
	// A lock belongs to a name in a pinned directory, not to the target inode.
	type lockLocation struct {
		parent confined.ObjectID
		name   string
	}
	held := make(map[lockLocation]*os.File)
	var releases []func()
	release := func() {
		for _, releaseOne := range slices.Backward(releases) {
			releaseOne()
		}
	}
	acquired := false
	defer func() {
		if !acquired {
			release()
		}
	}()
	for _, key := range slices.Sorted(maps.Keys(targets)) {
		target := targets[key]
		if !target.lock {
			continue
		}
		path := target.path
		folder, name := filepath.Dir(path), filepath.Base(path)
		if target.registry {
			if err := ensureLocalDirNoFollow(folder); err != nil {
				return nil, nil, errRegistrySaveFailed(err)
			}
		}
		dir, err := confined.OpenDirNoFollow(folder)
		if err != nil {
			return nil, nil, errLibraryChanged("")
		}
		releases = append(releases, func() { _ = dir.Close() })
		if err := checkRemovalTarget(ctx, dir, name, target.stamp, discovery.isOnlineOnly); err != nil {
			return nil, nil, err
		}
		meta, err := confined.FileHandleMeta(dir)
		if err != nil || !meta.IsDir {
			return nil, nil, errLibraryChanged("")
		}
		parent, known := meta.CompleteID()
		location := lockLocation{parent: parent, name: name}
		if known {
			if pinned := held[location]; pinned != nil {
				locks[key] = pinned
				continue
			}
		}
		unlock, err := auth.AcquireConfinedFileLock(ctx, dir, name, 0, discovery.isOnlineOnly)
		if err != nil {
			return nil, nil, mapConfinedLockError(name, err)
		}
		releases = append(releases, unlock)
		locks[key] = dir
		if known {
			held[location] = dir
		}
	}
	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, nil, err
	}
	current, err := inv.removalTargets(ctx, ids, reviewedPersonID, removePerson)
	if err != nil {
		return nil, nil, err
	}
	if !maps.EqualFunc(targets, current, sameRemovalInput) || !maps.EqualFunc(discovery.workspaceStamps, inv.workspaceStamps, sameOptionalStamp) || inv.regLoadedRevision != discovery.regLoadedRevision {
		return nil, nil, errLibraryChanged("")
	}
	for key, dir := range locks {
		path := current[key].path
		if err := checkRemovalTarget(ctx, dir, filepath.Base(path), current[key].stamp, inv.isOnlineOnly); err != nil {
			return nil, nil, err
		}
		live, err := confined.OpenDirNoFollow(filepath.Dir(path))
		if err != nil {
			return nil, nil, errLibraryChanged("")
		}
		err = locks.checkParent(live, filepath.Base(path))
		live.Close()
		if err != nil {
			return nil, nil, errLibraryChanged("")
		}
	}
	inv.removalLocks = locks
	inv.removalInputs = current
	acquired = true
	return inv, release, nil
}

// Cancellation stops further unlinks, never bookkeeping for completed ones.
func (s *Service) cancellableUnlink(ctx context.Context, inv *mutationInventory) func(VerifiedFile, []string, *FileStamp) error {
	return func(file VerifiedFile, roots []string, stamp *FileStamp) error {
		if err := ctx.Err(); err != nil {
			return err
		}
		if err := inv.checkRemovalInputs(ctx, file); err != nil {
			return err
		}
		return s.unlinkOutput(file, roots, stamp)
	}
}

func removalCleanupContext(ctx context.Context) (context.Context, context.CancelFunc) {
	return context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
}

// Windows will not replace a read-only destination even if its parent
// accepts a lock. POSIX rename permission is determined by the directory.
func (locks removalLocks) checkWritable(path string) error {
	if runtime.GOOS != "windows" {
		return nil
	}
	abs, err := filepath.Abs(path)
	if err != nil {
		return err
	}
	dir := locks[PathKey(abs)]
	if dir == nil {
		return errLibraryChanged("")
	}
	meta, err := confined.StatChildNoFollow(dir, filepath.Base(abs))
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	if meta.Mode.Perm()&0o222 == 0 {
		return os.ErrPermission
	}
	return nil
}

// Check that even a partial cleanup fits before unlinking. The removal only
// shrinks the file lists; account for the new revision and removal marker.
func (inv *mutationInventory) preflightRemoval(personID string, personCatalog *MyGenomesEntry) error {
	if inv.opts.RegistryPath != "" {
		if err := inv.removalLocks.checkWritable(strings.TrimSpace(inv.opts.RegistryPath)); err != nil {
			return errRegistrySaveFailed(err)
		}
		reg := *inv.reg
		reg.Registration = nil
		reg.Revision = newHexToken16()
		if personID != "" && personCatalog == nil {
			reg.People = maps.Clone(reg.People)
			person := reg.People[personID]
			person.Removed = true
			reg.People[personID] = person
		}
		if _, err := registryPayload(&reg); err != nil {
			return err
		}
	}
	for _, ov := range inv.allOverlays {
		if inv.removalInputs[PathKey(filepath.Join(ov.Folder, GenomeConfigFileName))].write {
			if !isAuthorizedCatalogDir(ov.Folder, inv.normRoots, inv.normMG) {
				return errLibraryChanged("")
			}
			if err := inv.removalLocks.checkWritable(filepath.Join(ov.Folder, GenomeConfigFileName)); err != nil {
				return errCatalogSaveFailed(ov.Folder, err)
			}
			if _, err := catalogPayload(ov); err != nil {
				return err
			}
		}
	}
	if personCatalog != nil {
		if err := inv.removalLocks.checkWritable(filepath.Join(personCatalog.Folder, GenomeConfigFileName)); err != nil {
			return errCatalogSaveFailed(personCatalog.Folder, err)
		}
		removed := *personCatalog
		removed.Removed = true
		_, err := catalogPayload(&removed)
		return err
	}
	return nil
}
