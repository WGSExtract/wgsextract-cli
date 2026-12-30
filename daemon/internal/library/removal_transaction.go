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

// The service policy and scan locks are outermost. Acquire the CLI-compatible
// metadata locks in path order and keep the parent handles until persistence.
// Every catalog can protect a lab alias, even one outside the selected person.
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
	held := locks[filepath.Join(dir.Name(), name)]
	if held == nil {
		return errLibraryChanged("")
	}
	pinned, err := confined.FileHandleMeta(held)
	if err != nil {
		return err
	}
	current, err := confined.FileHandleMeta(dir)
	if err != nil || !current.SameObject(pinned) {
		return errLibraryChanged("")
	}
	return nil
}

func (inv *mutationInventory) removalTargets(ids []string, removingPerson string) (map[string]*FileStamp, error) {
	targets := map[string]*FileStamp{}
	if path := strings.TrimSpace(inv.opts.RegistryPath); path != "" {
		abs, err := filepath.Abs(path)
		if err != nil {
			return nil, err
		}
		targets[abs] = inv.regStamp
	}
	// A selected person's first save may create a previously absent catalog.
	if folder := inv.personFolders[removingPerson][0]; removingPerson != "" && folder != "" && isGenomeWorkspaceFolder(folder, false, inv.normMG) {
		targets[filepath.Join(folder, GenomeConfigFileName)] = nil
	}
	for _, id := range ids {
		path := inv.locations[id]
		root, _, ok := findAllowedRootForPath(inv.normRoots, path)
		if !ok {
			continue
		}
		// Lock absent metadata too: a concurrent first save in an enclosing
		// folder could otherwise change the reviewed ownership during deletion.
		for dir := filepath.Dir(path); ; dir = filepath.Dir(dir) {
			targets[filepath.Join(dir, GenomeConfigFileName)] = nil
			targets[filepath.Join(dir, WorkspaceFileName)] = nil
			if PathKey(dir) == PathKey(root) || filepath.Dir(dir) == dir {
				break
			}
		}
	}
	for _, ov := range inv.allOverlays {
		targets[filepath.Join(ov.Folder, GenomeConfigFileName)] = ov.ConfigStamp
	}
	for folder, stamp := range inv.workspaceStamps {
		targets[filepath.Join(folder, WorkspaceFileName)] = stamp
	}
	return targets, nil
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
// inputs locked. Refuse a changed lock set rather than acquiring out of order.
func (s *Service) lockRemoval(ctx context.Context, discovery *mutationInventory, ids []string, removingPerson string) (*mutationInventory, func(), error) {
	if err := destructiveRemovalBlocker(discovery.lib.Truncated, discovery.provenanceIncomplete, discovery.provenanceOnlineOnly); err != nil {
		return nil, nil, err
	}
	targets, err := discovery.removalTargets(ids, removingPerson)
	if err != nil {
		return nil, nil, err
	}
	locks := removalLocks{}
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
	registryPath, err := filepath.Abs(strings.TrimSpace(discovery.opts.RegistryPath))
	if err != nil {
		return nil, nil, errRegistrySaveFailed(err)
	}
	for _, path := range slices.Sorted(maps.Keys(targets)) {
		folder, name := filepath.Dir(path), filepath.Base(path)
		if path == registryPath {
			if err := ensureLocalDirNoFollow(folder); err != nil {
				return nil, nil, errRegistrySaveFailed(err)
			}
		}
		dir, err := confined.OpenDirNoFollow(folder)
		if err != nil {
			return nil, nil, errLibraryChanged("")
		}
		releases = append(releases, func() { _ = dir.Close() })
		if err := checkRemovalTarget(ctx, dir, name, targets[path], discovery.isOnlineOnly); err != nil {
			return nil, nil, err
		}
		unlock, err := auth.AcquireConfinedFileLock(ctx, dir, name, 0, discovery.isOnlineOnly)
		if err != nil {
			return nil, nil, mapConfinedLockError(name, err)
		}
		releases = append(releases, unlock)
		locks[path] = dir
	}
	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, nil, err
	}
	current, err := inv.removalTargets(ids, removingPerson)
	if err != nil {
		return nil, nil, err
	}
	if !maps.EqualFunc(targets, current, sameOptionalStamp) || inv.regLoadedRevision != discovery.regLoadedRevision {
		return nil, nil, errLibraryChanged("")
	}
	for path, dir := range locks {
		if err := checkRemovalTarget(ctx, dir, filepath.Base(path), targets[path], inv.isOnlineOnly); err != nil {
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
	acquired = true
	return inv, release, nil
}

// Cancellation stops further unlinks, never bookkeeping for completed ones.
func (s *Service) cancellableUnlink(ctx context.Context) func(VerifiedFile, []string, *FileStamp) error {
	return func(file VerifiedFile, roots []string, stamp *FileStamp) error {
		if err := ctx.Err(); err != nil {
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
	dir := locks[abs]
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
func (inv *mutationInventory) preflightRemoval(ids []string, personID string, personCatalog *MyGenomesEntry) error {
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
	paths := map[string]bool{}
	for _, id := range ids {
		path := inv.locations[id]
		paths[PathKey(path)] = true
		for _, index := range formatIndexCandidates(path) {
			paths[PathKey(index)] = true
		}
	}
	for _, ov := range inv.allOverlays {
		affected := false
		for _, file := range ov.Files {
			if paths[PathKey(file.Path)] {
				affected = true
				break
			}
		}
		for _, path := range ov.PrimaryBySlot {
			if paths[PathKey(path)] {
				affected = true
				break
			}
		}
		if affected {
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
