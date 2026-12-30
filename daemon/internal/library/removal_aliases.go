package library

import (
	"bytes"
	"maps"
	"os"
	"path/filepath"
	"slices"
)

// The lock table shares a handle only for the same pinned parent and name.
// Hard-linked catalogs in two directories must still be saved separately.
func (inv *mutationInventory) catalogLock(entry *MyGenomesEntry) *os.File {
	return inv.removalLocks[PathKey(filepath.Join(entry.Folder, GenomeConfigFileName))]
}

// Catalog paths can resolve differently under two spellings of a folder.
// Check the exact unlink plan, not every possible index from discovery.
func (inv *mutationInventory) checkCatalogAliases(planKeys []string) error {
	first := make(map[*os.File]*MyGenomesEntry)
	for _, entry := range inv.allOverlays {
		key := PathKey(filepath.Join(entry.Folder, GenomeConfigFileName))
		if !inv.removalInputs[key].write {
			continue
		}
		lock := inv.removalLocks[key]
		if lock == nil {
			return errLibraryChanged("")
		}
		previous := first[lock]
		if previous == nil {
			first[lock] = entry
			continue
		}
		if !sameOptionalStamp(previous.ConfigStamp, entry.ConfigStamp) || previous.configDigest != entry.configDigest {
			return errLibraryChanged("")
		}
		left, err := catalogRemovalIntent(previous, planKeys)
		if err != nil {
			return err
		}
		right, err := catalogRemovalIntent(entry, planKeys)
		if err != nil {
			return err
		}
		if !slices.Equal(left.triggers, right.triggers) || !bytes.Equal(left.payload, right.payload) {
			return errLibraryChanged("")
		}
	}
	return nil
}

// Matching final documents alone would miss a conflict on a partial unlink:
// each record and primary slot must be dropped by the same completed path.
type removalIntent struct {
	triggers []string
	payload  []byte
}

func catalogRemovalIntent(entry *MyGenomesEntry, planKeys []string) (removalIntent, error) {
	selected := make(map[string]string, len(planKeys))
	for _, key := range planKeys {
		selected[key] = key
	}
	intent := removalIntent{}
	for _, file := range entry.Files {
		intent.triggers = append(intent.triggers, selected[PathKey(file.Path)])
	}
	for _, slot := range primarySlotKeys {
		intent.triggers = append(intent.triggers, selected[PathKey(entry.PrimaryBySlot[slot])])
	}
	// removeFilesFromEntry replaces the file slice but edits these maps in place.
	projected := *entry
	projected.Raw = maps.Clone(entry.Raw)
	projected.PrimaryBySlot = maps.Clone(entry.PrimaryBySlot)
	projected.PrimaryByPathKey = maps.Clone(entry.PrimaryByPathKey)
	if removeFilesFromEntry(&projected, planKeys) {
		payload, err := catalogPayload(&projected)
		if err != nil {
			return removalIntent{}, err
		}
		intent.payload = payload
	}
	return intent, nil
}
