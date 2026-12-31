package library

import (
	"context"
	"crypto/sha256"
	"path/filepath"
	"slices"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// Every known catalog can protect a lab alias. Only catalogs participating
// in this removal and the registry require write locks. For the others keep
// the digest of the actual read and check again after planning.
type removalInput struct {
	path     string
	stamp    *FileStamp
	digest   [sha256.Size]byte
	lock     bool
	write    bool
	registry bool
}

type removalInputs map[string]removalInput

func sameRemovalInput(a, b removalInput) bool {
	return a.lock == b.lock && a.write == b.write && a.registry == b.registry && sameOptionalStamp(a.stamp, b.stamp) && a.digest == b.digest
}

// AllowedRootsAccessOnly excludes external folders from the normal walk.
// Read their actual ownership documents rather than inventing an absence.
func (inv *mutationInventory) discoverRemovalCatalogs(ctx context.Context, ids []string, reviewedPersonID string) (removalInputs, error) {
	// The confirmation includes the entire preview, even when only a subset
	// was selected. Discover the same hidden owners for both computations.
	if reviewedPersonID != "" {
		if person := findPerson(inv.lib, reviewedPersonID); person != nil {
			ids = slices.Clone(ids)
			for _, file := range person.Files {
				if isDeletableFileOrigin(file.Origin) {
					ids = append(ids, file.ID)
				}
			}
		}
	}
	inputs := removalInputs{}
	walk := ownershipWalk{inv: inv}
	for _, id := range ids {
		path := inv.locations[id]
		root, _, ok := findAllowedRootForPath(inv.normRoots, path)
		if !ok {
			continue
		}
		walk.file, walk.fileID = path, id
		for folder := filepath.Dir(path); ; folder = filepath.Dir(folder) {
			name := filepath.Join(folder, GenomeConfigFileName)
			key := PathKey(name)
			if _, known := inputs[key]; known {
				break
			}
			inputs[key] = removalInput{path: name}
			if inv.catalogByFolder[PathKey(folder)] == nil {
				dir, err := confined.OpenDirNoFollow(folder)
				if err != nil {
					return nil, errLibraryChanged("")
				}
				err = walk.catalog(ctx, dir, folder)
				dir.Close()
				if ae, ok := AsAPIError(err); ok && ae.Reason == "online_only" {
					return nil, errProvenanceIncomplete(true)
				}
				if err != nil {
					return nil, err
				}
			}
			if PathKey(folder) == PathKey(root) || filepath.Dir(folder) == folder {
				break
			}
		}
	}
	// A lab alias can be outside the walk but inside a permitted folder.
	inv.prot.addCatalogs(ctx, inv.allOverlays, effectiveScanRoots(inv.normRoots, inv.normMG))
	return inputs, ctx.Err()
}

func (inv *mutationInventory) removalTargets(ctx context.Context, ids []string, reviewedPersonID string, removePerson bool) (removalInputs, error) {
	inputs, err := inv.discoverRemovalCatalogs(ctx, ids, reviewedPersonID)
	if err != nil {
		return nil, err
	}
	roots := effectiveScanRoots(inv.normRoots, inv.normMG)
	paths := map[string]bool{}
	objects := map[confined.ObjectID]bool{}
	for _, id := range ids {
		path := inv.locations[id]
		if path == "" {
			continue
		}
		paths[PathKey(path)] = true
		if obj, ok := inv.stamps[id].metaIdentity().CompleteID(); ok {
			objects[obj] = true
		}
		if reviewedPersonID != "" {
			for _, index := range formatIndexCandidates(path) {
				paths[PathKey(index)] = true
				if vf, err := VerifyRegularFileInRoots(index, inv.normRoots); err == nil {
					if obj, ok := vf.Stamp.metaIdentity().CompleteID(); ok {
						objects[obj] = true
					}
				}
			}
		}
	}
	aliasesTarget := func(path string) bool {
		if !isPathWithinAnyRootFold(path, roots) {
			return false
		}
		meta, err := statLocalPathNoFollow(path)
		return err == nil && objects[meta.ObjectID()]
	}
	owner := inv.personFolders[reviewedPersonID][0]
	if removePerson && owner != "" && isGenomeWorkspaceFolder(owner, false, inv.normMG) {
		path := filepath.Join(owner, GenomeConfigFileName)
		inputs[PathKey(path)] = removalInput{path: path, lock: true, write: true}
	}
	for _, ov := range inv.allOverlays {
		path := filepath.Join(ov.Folder, GenomeConfigFileName)
		write := removePerson && owner != "" && PathKey(owner) == PathKey(ov.Folder)
		alias := false
		for _, file := range ov.Files {
			if paths[PathKey(file.Path)] {
				write = true
				break
			}
			alias = alias || aliasesTarget(file.Path)
		}
		for _, primary := range ov.PrimaryBySlot {
			if paths[PathKey(primary)] {
				write = true
				break
			}
			alias = alias || aliasesTarget(primary)
		}
		for _, excluded := range ov.Excluded {
			name := resolveCatalogPath(ov.Folder, excluded)
			alias = alias || paths[PathKey(name)] || aliasesTarget(name)
		}
		inputs[PathKey(path)] = removalInput{path: path, stamp: ov.ConfigStamp, digest: ov.configDigest, lock: write || alias, write: write}
	}
	if path := strings.TrimSpace(inv.opts.RegistryPath); path != "" {
		abs, err := filepath.Abs(path)
		if err != nil {
			return nil, errRegistrySaveFailed(err)
		}
		inputs[PathKey(abs)] = removalInput{path: abs, stamp: inv.regStamp, lock: true, registry: true}
	}
	return inputs, ctx.Err()
}

func (inv *mutationInventory) checkRemovalInputs(ctx context.Context, file VerifiedFile) error {
	for key, input := range inv.removalInputs {
		if err := ctx.Err(); err != nil {
			return err
		}
		folder := filepath.Dir(input.path)
		dir, err := confined.OpenDirNoFollow(folder)
		if err != nil {
			return errLibraryChanged("")
		}
		if input.lock && confined.VerifySameDirectory(inv.removalLocks[key], dir) != nil {
			dir.Close()
			return errLibraryChanged("")
		}
		if input.registry {
			err = checkRemovalTarget(ctx, dir, filepath.Base(input.path), input.stamp, inv.isOnlineOnly)
			dir.Close()
			if err != nil {
				return err
			}
			continue
		}
		data, stamp, online, exists, err := readConfinedChildBytes(ctx, dir, folder, GenomeConfigFileName, MaxCatalogBytes, inv.isOnlineOnly)
		dir.Close()
		if err != nil || online || exists != (input.stamp != nil) {
			return errLibraryChanged("")
		}
		if exists && (!stamp.metaIdentity().ObjectID().Valid() || stamp != *input.stamp || sha256.Sum256(data) != input.digest) {
			return errLibraryChanged("")
		}
	}
	// A newly linked lab alias changes the protection set even if no
	// catalog bytes changed. Rebuild protections without dropping older ones.
	inv.prot.addCatalogs(ctx, inv.allOverlays, effectiveScanRoots(inv.normRoots, inv.normMG))
	if inv.prot.isProtectedLab(file.Path, fileIdentityFromStamp(file.Stamp)) {
		return errLibraryChanged("")
	}
	return ctx.Err()
}
