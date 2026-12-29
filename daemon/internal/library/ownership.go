package library

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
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
		reason, detail = "limit", "The ownership check reached its time or size limit at %s. Check folder access or reduce the number or size of catalogs."
	}
	return &APIError{Status: http.StatusConflict, Code: "library_truncated", Reason: reason, Path: path, Message: fmt.Sprintf(detail, path)}
}

type ownershipWalk struct {
	inv                       *mutationInventory
	remainingDepth            map[string]int
	bytes                     int64
	file, fileID, destination string
}

// A previous registration in the same batch may have just created a person
// whose folder is beyond the display budget.
func (inv *mutationInventory) ownershipPerson(id string) *LibraryPerson {
	if person := findPerson(inv.lib, id); person != nil || !inv.lib.Truncated {
		return person
	}
	if inv.reg.People[id].Removed {
		return nil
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

// A nested entry owns its own folder. An ancestor can still explicitly
// record the file or name it as a primary.
func nearestOwnershipCatalog(path string, catalogs map[string]*MyGenomesEntry) *MyGenomesEntry {
	for dir := filepath.Dir(PathKey(path)); ; {
		if entry := catalogs[dir]; entry != nil {
			return entry
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			return nil
		}
		dir = parent
	}
}

func (entry *MyGenomesEntry) claimsFile(key string, nearest *MyGenomesEntry) bool {
	_, recorded := entry.OriginByPathKey[key]
	_, primary := entry.PrimaryByPathKey[key]
	_, excluded := entry.ExcludedPathKeys[key]
	return recorded || primary || (entry == nearest && !excluded)
}

// Index only displayed files, so checking the listing for competing claims
// doesn't require walking every catalog for every file or opening more files.
func markOwnershipConflicts(people []LibraryPerson, locations map[string]string, owners, catalogs map[string]*MyGenomesEntry) {
	type displayedFile struct {
		file  *LibraryFile
		owner *MyGenomesEntry
	}
	displayed := make(map[string]displayedFile)
	for _, person := range people {
		owner := owners[person.ID]
		if owner == nil {
			continue
		}
		for i := range person.Files {
			file := &person.Files[i]
			path := locations[file.ID]
			key := PathKey(path)
			displayed[key] = displayedFile{file, owner}
			nearest := nearestOwnershipCatalog(path, catalogs)
			if nearest != nil && nearest != owner && !nearest.Removed && nearest.claimsFile(key, nearest) {
				file.OwnershipConflict = true
			}
		}
	}
	for _, entry := range catalogs {
		if entry.Removed {
			continue
		}
		mark := func(key string) {
			if d, ok := displayed[key]; ok && d.owner != entry {
				d.file.OwnershipConflict = true
			}
		}
		for key := range entry.OriginByPathKey {
			mark(key)
		}
		for key := range entry.PrimaryByPathKey {
			mark(key)
		}
	}
}

// A same-owner move is normally a no-op. After an incomplete rollback even
// the displayed owner may have other claims to release, including ones found
// only by the supplementary scan.
func (inv *mutationInventory) hasOtherClaim(path, personID string) bool {
	dest := inv.catalogByFolder[PathKey(inv.personFolders[personID][0])]
	if inv.normMG == "" || dest == nil {
		return false
	}
	key := PathKey(path)
	nearest := nearestOwnershipCatalog(path, inv.catalogByFolder)
	for _, entry := range inv.allOverlays {
		if !entry.Removed && PathKey(entry.Folder) != PathKey(dest.Folder) && entry.claimsFile(key, nearest) {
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
	nearest := nearestOwnershipCatalog(path, inv.catalogByFolder)
	var sources []*MyGenomesEntry
	for _, entry := range inv.allOverlays {
		if dest != nil && PathKey(entry.Folder) == PathKey(dest.Folder) {
			continue
		}
		if !entry.claimsFile(key, nearest) {
			continue
		}
		if err := requireWritableCatalog(inv, entry.Folder, entry, action); err != nil {
			return nil, err
		}
		if !isAuthorizedCatalogDir(entry.Folder, inv.normRoots, inv.normMG) {
			return nil, errLibraryReadOnly(fmt.Sprintf("Cannot update %s in %s. Check the folder permissions.", GenomeConfigFileName, entry.Folder))
		}
		sources = append(sources, entry)
	}
	return sources, nil
}

// Cloud probes fail closed on cancellation. Don't describe an interrupted
// request as a placeholder, or hide a separate failure during recovery.
func preserveOwnershipCancellation(ctx context.Context, err *error) {
	if ctx == nil || ctx.Err() == nil {
		return
	}
	if ae, ok := AsAPIError(*err); ok && (ae.Code == "online_only" || ae.Code == defaultLibraryPolicy.OnlineOnlyRefusalCode() || ae.Reason == "online_only") {
		*err = ctx.Err()
	}
}

// Save a copy so the original file records, exclusions and primary slots
// remain available for a stamp-checked rollback.
func ownershipCopy(entry *MyGenomesEntry) *MyGenomesEntry {
	next := *entry
	next.Files = slices.Clone(entry.Files)
	next.Raw = maps.Clone(entry.Raw)
	next.Excluded = slices.Clone(entry.Excluded)
	next.ExcludedPathKeys = maps.Clone(entry.ExcludedPathKeys)
	next.PrimaryBySlot = maps.Clone(entry.PrimaryBySlot)
	next.PrimaryByPathKey = maps.Clone(entry.PrimaryByPathKey)
	next.OriginByPathKey = maps.Clone(entry.OriginByPathKey)
	return &next
}

func (inv *mutationInventory) transferOwnership(ctx context.Context, dest *MyGenomesEntry, sources []*MyGenomesEntry, rec CatalogFileRecord) error {
	next := ownershipCopy(dest)
	addFileToEntry(next, rec)
	if rec.Role == "fastq" {
		observations, err := inv.readObservationsForEntry(ctx, next)
		if err != nil {
			return err
		}
		chooseEntryReadDefaults(next, observations)
	}
	if err := WriteGenomeConfigConfined(ctx, next, inv.isOnlineOnly); err != nil {
		return err
	}
	dest.ConfigStamp = next.ConfigStamp
	written := []*MyGenomesEntry{dest}

	// After the first save, finish or restore even on disconnect. Each
	// confined lock has its own timeout, including stale-lock recovery.
	if ctx != nil {
		ctx = context.WithoutCancel(ctx)
	}
	nearest := nearestOwnershipCatalog(rec.Path, inv.catalogByFolder)
	for _, entry := range sources {
		next := ownershipCopy(entry)
		if !removeFilesFromEntryOpt(next, []string{rec.Path}, entry == nearest) {
			continue
		}
		if err := WriteGenomeConfigConfined(ctx, next, inv.isOnlineOnly); err != nil {
			var failed []string
			for _, original := range slices.Backward(written) {
				if restoreErr := WriteGenomeConfigConfined(ctx, original, inv.isOnlineOnly); restoreErr != nil {
					path := filepath.Join(original.Folder, GenomeConfigFileName)
					log.Printf("wgsextractd: ownership transfer failed (%v); could not restore %q: %v", err, path, restoreErr)
					failed = append(failed, path)
				}
			}
			if len(failed) != 0 {
				paths := strings.Join(failed, "; ")
				return &APIError{
					Status: http.StatusInternalServerError, Code: "ownership_restore_failed",
					Reason: "restore_failed", Path: paths,
					Message: fmt.Sprintf("Could not restore these catalogs: %s. Refresh the Library, then move the file again.", paths),
				}
			}
			return err
		}
		entry.ConfigStamp = next.ConfigStamp
		written = append(written, entry)
	}
	inv.ownershipTransferred = true
	delete(inv.reg.Assignments, PathID(rec.Path))
	return nil
}

// completeOwnership runs under the mutation locks. The registry was read in
// full by scanForMutationLocked. Supplement only the catalog side, without
// changing the listing, its version, or the file selected by the caller.
func (s *Service) completeOwnership(ctx context.Context, inv *mutationInventory, file, destination string) error {
	if !inv.lib.Truncated {
		return nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	budget, cancel := context.WithTimeout(ctx, time.Duration(libraryLimits.OwnershipTimeoutSeconds)*time.Second)
	defer cancel()
	// A blocked filesystem call may outlive the deadline. Allow just one
	// read-only probe per service; on timeout discard its private inventory
	// rather than holding scanMu until a network volume responds.
	select {
	case s.ownershipProbe <- struct{}{}:
	default:
		return ownershipReadError(file, confined.ErrTooLarge)
	}
	done := make(chan error, 1)
	go func() {
		err := inv.supplementOwnership(budget, file, destination)
		<-s.ownershipProbe
		done <- err
	}()
	select {
	case err := <-done:
		if budget.Err() == nil {
			return err
		}
	case <-budget.Done():
	}
	if ctx.Err() != nil {
		return ctx.Err()
	}
	return ownershipReadError(file, confined.ErrTooLarge)
}

func (inv *mutationInventory) supplementOwnership(budget context.Context, file, destination string) error {
	walk := ownershipWalk{inv: inv, remainingDepth: make(map[string]int), file: file, fileID: PathID(file), destination: destination}
	before := len(inv.allOverlays)
	err := dataless.WithoutMaterialization(func() error {
		roots := inv.scanRoots
		if inv.normMG != "" {
			// Even a nested My Genomes root must be checked for unsafe ancestors.
			roots = append([]string{inv.normMG}, roots...)
		}
		for _, root := range roots {
			if walk.remainingDepth[PathKey(root)] == libraryLimits.MaxOwnershipDepth {
				continue
			}
			if err := budget.Err(); err != nil {
				return err
			}
			fd, err := confined.OpenDirNoFollow(root)
			if errors.Is(err, os.ErrNotExist) {
				continue // A new library need not have its My Genomes folder yet.
			}
			if err != nil {
				if root == inv.normMG || walk.relevant(root, nil) {
					return ownershipReadError(root, err)
				}
				continue
			}
			err = walk.dir(budget, fd, root, libraryLimits.MaxOwnershipDepth)
			_ = fd.Close()
			if err != nil {
				return err
			}
		}
		if len(inv.allOverlays) > before {
			inv.prot.addCatalogs(budget, inv.allOverlays[before:], inv.scanRoots)
		}
		return budget.Err()
	})
	if err != nil {
		return err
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
	return budget.Err()
}

// A broken unrelated catalog is not evidence of an owner. The selected
// destination, enclosing folders, registry history and parseable records are.
func (w *ownershipWalk) relevant(folder string, entry *MyGenomesEntry) bool {
	pid := PathID(folder)
	if w.destination == pid || isPathWithinRoot(w.file, folder) || w.inv.reg.Assignments[w.fileID].Person == pid {
		return true
	}
	if saved := w.inv.reg.Registration; saved != nil && saved.FileID == w.fileID && saved.PersonID == pid {
		return true
	}
	if entry == nil || entry.Removed {
		return false
	}
	key := PathKey(w.file)
	_, recorded := entry.OriginByPathKey[key]
	_, excluded := entry.ExcludedPathKeys[key]
	return recorded || excluded || entry.PrimaryByPathKey[key] != ""
}

func (w *ownershipWalk) dir(ctx context.Context, fd *os.File, path string, remaining int) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	// A nested scan root can reach deeper than the first pass from My Genomes.
	key := PathKey(path)
	if previous, seen := w.remainingDepth[key]; seen && previous >= remaining {
		return nil
	}
	if slices.ContainsFunc(w.inv.normRefRoots, func(root string) bool {
		return isPathWithinRoot(path, root)
	}) {
		return nil
	}
	w.remainingDepth[key] = remaining
	if len(w.remainingDepth) > libraryLimits.MaxOwnershipFolders {
		return ownershipReadError(path, confined.ErrTooLarge)
	}
	if online, err := w.inv.isOnlineOnly(ctx, path); err != nil || online {
		if w.relevant(path, nil) {
			return ownershipReadError(path, confined.ErrOnlineOnly)
		}
		return nil
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if IsReferenceFolder(fd, filepath.Base(path)) {
		return nil
	}
	if err := w.catalog(ctx, fd, path); err != nil {
		return err
	}
	// Match the Python My Genomes layout, including nested person catalogs.
	if remaining == 0 {
		return nil
	}
	for {
		if err := ctx.Err(); err != nil {
			return err
		}
		batch, err := fd.ReadDir(readDirBatchSize)
		if err != nil && !errors.Is(err, io.EOF) {
			if w.relevant(path, nil) {
				return ownershipReadError(path, err)
			}
			return nil
		}
		for _, item := range batch {
			if !item.IsDir() || !IsVisibleName(item.Name()) || item.Type()&os.ModeSymlink != 0 {
				continue
			}
			child := filepath.Join(path, item.Name())
			childFD, err := confined.OpenChildDirNoFollow(fd, item.Name())
			if err != nil {
				if w.relevant(child, nil) {
					return ownershipReadError(child, err)
				}
				continue
			}
			err = w.dir(ctx, childFD, child, remaining-1)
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
	key := PathKey(path)
	if known := w.inv.catalogByFolder[key]; known != nil && !known.Malformed && !known.ConfigOnlineOnly {
		return nil
	}
	catalog := filepath.Join(path, GenomeConfigFileName)
	result, stamp := ReadGenomeConfigConfined(ctx, fd, path, w.inv.isOnlineOnly)
	if result.Unreadable {
		if !w.relevant(path, result.Entry) {
			return nil
		}
		if result.OnlineOnly {
			return ownershipReadError(catalog, confined.ErrOnlineOnly)
		}
		meta, err := confined.StatChildNoFollow(fd, GenomeConfigFileName)
		if meta.IsSymlink {
			err = confined.ErrSymlink
		} else if meta.Size > MaxCatalogBytes {
			err = confined.ErrTooLarge
		}
		return ownershipReadError(catalog, err)
	}
	if known := w.inv.catalogByFolder[key]; known != nil {
		if !sameOptionalStamp(known.ConfigStamp, stamp) {
			return errLibraryChanged("")
		}
	} else if entry := result.Entry; entry != nil {
		w.bytes += stamp.Size
		if w.bytes > libraryLimits.MaxOwnershipBytes {
			return ownershipReadError(catalog, confined.ErrTooLarge)
		}
		w.inv.allOverlays = append(w.inv.allOverlays, entry)
		w.inv.catalogByFolder[key] = entry
	}
	return nil
}
