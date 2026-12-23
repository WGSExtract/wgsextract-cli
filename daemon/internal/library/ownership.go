package library

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"slices"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

// Catalogs may be nested under any inventory root. Bound the metadata walk
// independently of the file listing; never inspect genome contents here.
const (
	maxOwnershipEntries = 200_000
	maxOwnershipDepth   = 32
	maxOwnershipBytes   = 16 << 20
)

func ownershipReadError(path string, cause error) error {
	if errors.Is(cause, context.Canceled) || errors.Is(cause, context.DeadlineExceeded) {
		return cause
	}
	reason, detail := "unreadable", "Could not read %s. Check its contents and permissions."
	switch {
	case errors.Is(cause, confined.ErrSymlink):
		reason, detail = "link", "Cannot check ownership through a link at %s. Use the original file or folder."
	case errors.Is(cause, confined.ErrOnlineOnly):
		reason, detail = "online_only", "Make %s available offline before assigning this file."
	case errors.Is(cause, confined.ErrTooLarge):
		reason, detail = "limit", "The ownership check reached its limit at %s. Reduce the number or depth of folders or the size of their catalogs."
	}
	return &APIError{Status: http.StatusConflict, Code: "library_truncated", Reason: reason, Path: path, Message: fmt.Sprintf(detail, path)}
}

type ownershipWalk struct {
	inv     *mutationInventory
	seen    map[string]bool
	entries int
	bytes   int64
}

// A previous registration in the same batch may have just created a person
// whose folder is beyond the display budget.
func (inv *mutationInventory) ownershipPerson(id string) *LibraryPerson {
	if inv.reg.People[id].Removed {
		return nil
	}
	if person := findPerson(inv.lib, id); person != nil {
		return person
	}
	for _, entry := range inv.allOverlays {
		if !entry.Removed && PathID(entry.Folder) == id {
			root, _ := matchLongestScanRoot(entry.Folder, inv.scanRoots)
			inv.personFolders[id] = [2]string{entry.Folder, root}
			return &LibraryPerson{ID: id, Name: entry.Name}
		}
	}
	return nil
}

func (inv *mutationInventory) otherCatalogClaims(path, personID string) bool {
	key := PathKey(path)
	for _, entry := range inv.allOverlays {
		if _, claimed := entry.OriginByPathKey[key]; claimed && !entry.Removed && PathID(entry.Folder) != personID {
			return true
		}
	}
	return false
}

// Check every catalog we will release before creating or saving a destination.
func (inv *mutationInventory) ownershipSources(path string, dest *MyGenomesEntry, action string) ([]*MyGenomesEntry, error) {
	if err := checkEnclosingUnreadableCatalogs(inv, path, action); err != nil {
		return nil, err
	}
	key := PathKey(path)
	var sources []*MyGenomesEntry
	for _, entry := range inv.allOverlays {
		if dest != nil && PathKey(entry.Folder) == PathKey(dest.Folder) {
			continue
		}
		_, recorded := entry.OriginByPathKey[key]
		_, primary := entry.PrimaryByPathKey[key]
		_, excluded := entry.ExcludedPathKeys[key]
		if !recorded && !primary && (excluded || !isPathWithinRoot(path, entry.Folder)) {
			continue
		}
		if err := requireWritableCatalog(inv, entry.Folder, entry, action); err != nil {
			return nil, err
		}
		if !isAuthorizedCatalogDir(entry.Folder, inv.normRoots, inv.normMG) || !isDirWritable(entry.Folder) {
			return nil, errLibraryReadOnly(fmt.Sprintf("Cannot update %s in %s. Check the folder permissions.", GenomeConfigFileName, entry.Folder))
		}
		sources = append(sources, entry)
	}
	return sources, nil
}

func (inv *mutationInventory) releaseOwnership(ctx context.Context, sources []*MyGenomesEntry, path string) error {
	for _, entry := range sources {
		if removeFilesFromEntryOpt(entry, []string{path}, true) {
			if err := WriteGenomeConfigConfined(ctx, entry, inv.isOnlineOnly); err != nil {
				return err
			}
		}
	}
	delete(inv.reg.Assignments, PathID(path))
	return nil
}

// completeOwnership runs under the mutation locks. The registry was read in
// full by mutationInventoryLocked. Supplement only the catalog side, without
// changing the listing, its version, or the file selected by the caller.
func (inv *mutationInventory) completeOwnership(ctx context.Context, file string) error {
	if !inv.lib.Truncated && !inv.provenanceIncomplete {
		return nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	walk := ownershipWalk{inv: inv, seen: make(map[string]bool)}
	before := len(inv.allOverlays)
	err := dataless.WithoutMaterialization(func() error {
		roots := inv.scanRoots
		if inv.normMG != "" {
			// Even a nested My Genomes root must be checked for unsafe ancestors.
			roots = append([]string{inv.normMG}, roots...)
		}
		for _, root := range roots {
			if walk.seen[PathKey(root)] {
				continue
			}
			fd, err := confined.OpenDirNoFollow(root)
			if errors.Is(err, os.ErrNotExist) {
				continue // A new library need not have its My Genomes folder yet.
			}
			if err != nil {
				return ownershipReadError(root, err)
			}
			err = walk.dir(ctx, fd, root, 0)
			_ = fd.Close()
			if err != nil {
				return err
			}
		}
		return ctx.Err()
	})
	if err != nil {
		return err
	}
	if len(inv.allOverlays) > before {
		inv.prot.addCatalogs(inv.allOverlays[before:], inv.scanRoots)
	}
	key := PathKey(file)
	var nearest *MyGenomesEntry
	claimed := false
	for _, entry := range inv.allOverlays {
		if entry.Removed {
			continue
		}
		if isPathWithinRoot(file, entry.Folder) && (nearest == nil || len(entry.Folder) > len(nearest.Folder)) {
			nearest = entry
		}
		for _, record := range entry.Files {
			if _, genome := genomeRoles[record.Role]; !genome || PathKey(record.Path) != key {
				continue
			}
			if record.Hidden {
				return errFileUnlisted()
			}
			claimed = true
		}
	}
	if nearest != nil && !claimed {
		if _, excluded := nearest.ExcludedPathKeys[key]; excluded {
			return errFileUnlisted()
		}
	}
	return ctx.Err()
}

func (w *ownershipWalk) dir(ctx context.Context, fd *os.File, path string, depth int) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if w.seen[PathKey(path)] || slices.ContainsFunc(w.inv.normRefRoots, func(root string) bool {
		return isPathWithinRoot(path, root)
	}) {
		return nil
	}
	w.seen[PathKey(path)] = true
	if depth > maxOwnershipDepth {
		return ownershipReadError(path, confined.ErrTooLarge)
	}
	if online, err := w.inv.isOnlineOnly(ctx, path); err != nil {
		return ownershipReadError(path, err)
	} else if online {
		return ownershipReadError(path, confined.ErrOnlineOnly)
	}
	if IsReferenceFolder(fd, filepath.Base(path)) {
		return nil
	}
	if err := w.catalog(ctx, fd, path); err != nil {
		return err
	}
	for {
		if err := ctx.Err(); err != nil {
			return err
		}
		batch, err := fd.ReadDir(readDirBatchSize)
		if err != nil && !errors.Is(err, io.EOF) {
			return ownershipReadError(path, err)
		}
		w.entries += len(batch)
		if w.entries > maxOwnershipEntries {
			return ownershipReadError(path, confined.ErrTooLarge)
		}
		for _, item := range batch {
			if !item.IsDir() || !IsVisibleName(item.Name()) || item.Type()&os.ModeSymlink != 0 {
				continue
			}
			child := filepath.Join(path, item.Name())
			childFD, err := confined.OpenChildDirNoFollow(fd, item.Name())
			if err != nil {
				return ownershipReadError(child, err)
			}
			err = w.dir(ctx, childFD, child, depth+1)
			_ = childFD.Close()
			if err != nil {
				return err
			}
		}
		if len(batch) == 0 || errors.Is(err, io.EOF) {
			return ctx.Err()
		}
	}
}

func (w *ownershipWalk) catalog(ctx context.Context, fd *os.File, path string) error {
	catalog := filepath.Join(path, GenomeConfigFileName)
	result, stamp := ReadGenomeConfigConfined(ctx, fd, path, w.inv.isOnlineOnly)
	if result.OnlineOnly {
		if !w.inv.lib.Truncated && w.inv.unreadableCatalogs[path] {
			return errOnlineOnly(fmt.Sprintf("Make %s available offline before assigning this file.", catalog))
		}
		return ownershipReadError(catalog, confined.ErrOnlineOnly)
	}
	if result.Unreadable {
		meta, err := confined.StatChildNoFollow(fd, GenomeConfigFileName)
		if meta.IsSymlink {
			err = confined.ErrSymlink
		} else if meta.Size > MaxCatalogBytes {
			err = confined.ErrTooLarge
		}
		return ownershipReadError(catalog, err)
	}
	if known := w.inv.catalogByFolder[path]; known != nil {
		if !sameOptionalStamp(known.ConfigStamp, stamp) {
			return errLibraryChanged("")
		}
	} else if entry := result.Entry; entry != nil {
		w.bytes += stamp.Size
		if w.bytes > maxOwnershipBytes {
			return ownershipReadError(catalog, confined.ErrTooLarge)
		}
		w.inv.allOverlays = append(w.inv.allOverlays, entry)
		w.inv.catalogByFolder[path] = entry
	}
	return nil
}
