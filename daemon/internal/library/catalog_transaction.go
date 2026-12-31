package library

import (
	"context"
	"fmt"
	"log"
	"net/http"
	"path/filepath"
	"slices"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// Keep the exact before-image and the stamp of our replacement until the
// registry commits. A nil before-image means this edit created the catalog.
type catalogWrite struct {
	folder        string
	previous      []byte
	saved         *FileStamp
	createdFolder *confined.ObjectID
}

func (inv *mutationInventory) createCatalog(ctx context.Context, name, kind, note, relationship string) (*MyGenomesEntry, error) {
	entry, err := createMyGenomesEntryWithLegacyIDConfined(ctx, inv.normMG, name, kind, note, relationship, "", "", inv.isOnlineOnly)
	if err != nil {
		return nil, err
	}
	// Only remove the empty directory if it is still the one we created.
	meta, _ := statLocalPathNoFollow(entry.Folder)
	id := meta.ObjectID()
	inv.catalogWrites = append(inv.catalogWrites, catalogWrite{folder: entry.Folder, saved: entry.ConfigStamp, createdFolder: &id})
	return entry, nil
}

func (inv *mutationInventory) saveCatalog(ctx context.Context, entry *MyGenomesEntry) error {
	undo := catalogWrite{folder: entry.Folder}
	if err := inv.removalLocks.writeGenomeConfigConfined(ctx, entry, inv.isOnlineOnly, &undo); err != nil {
		return inv.rollbackCatalogs(ctx, err)
	}
	// Moving or registering into a new person also saves the file record.
	// Undo both saves together, not by restoring an empty person first.
	if n := len(inv.catalogWrites); n > 0 && inv.catalogWrites[n-1].folder == entry.Folder {
		inv.catalogWrites[n-1].saved = entry.ConfigStamp
	} else {
		undo.saved = entry.ConfigStamp
		inv.catalogWrites = append(inv.catalogWrites, undo)
	}
	return nil
}

func (inv *mutationInventory) restoreCatalog(ctx context.Context, write catalogWrite) (string, error) {
	path := filepath.Join(write.folder, GenomeConfigFileName)
	if write.saved == nil {
		return path, errLibraryChanged("")
	}
	entry := &MyGenomesEntry{Folder: write.folder, ConfigStamp: write.saved}
	if err := inv.removalLocks.replaceGenomeConfigConfined(ctx, entry, inv.isOnlineOnly, write.previous, nil); err != nil {
		return path, err
	}
	if write.createdFolder == nil {
		return "", nil
	}
	// The catalog is gone. A cleanup failure now concerns the directory.
	path = write.folder
	parent, err := confined.OpenDirNoFollow(filepath.Dir(write.folder))
	if err != nil {
		return path, err
	}
	defer parent.Close()
	name := filepath.Base(write.folder)
	meta, err := confined.StatChildNoFollow(parent, name)
	if err != nil {
		return path, err
	}
	if !write.createdFolder.Valid() || meta.ObjectID() != *write.createdFolder {
		return path, errLibraryChanged("")
	}
	return path, confined.RemoveSameDirChildNoFollow(parent, name, meta)
}

func (inv *mutationInventory) rollbackCatalogs(ctx context.Context, cause error) error {
	if inv.removalLocks != nil {
		var cancel context.CancelFunc
		ctx, cancel = removalCleanupContext(ctx)
		defer cancel()
	} else if ctx != nil {
		ctx = context.WithoutCancel(ctx)
	}
	var failed []string
	for _, write := range slices.Backward(inv.catalogWrites) {
		if path, err := inv.restoreCatalog(ctx, write); err != nil {
			log.Printf("wgsextractd: library edit failed (%v); could not restore %q: %v", cause, path, err)
			failed = append(failed, path)
		}
	}
	inv.catalogWrites = nil
	if len(failed) == 0 {
		return cause
	}
	paths := strings.Join(failed, "; ")
	code, advice := "catalog_restore_failed", "Refresh the Library and check the changes."
	if inv.ownershipTransferred {
		code, advice = "ownership_restore_failed", "Refresh the Library, then move the file again."
	}
	return &APIError{
		Status: http.StatusInternalServerError, Code: code, Reason: "restore_failed", Path: paths,
		Message: fmt.Sprintf("The change wasn't saved, and these catalogs could not be restored: %s. %s", paths, advice),
	}
}
