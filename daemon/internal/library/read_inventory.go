package library

import (
	"fmt"
	"path/filepath"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

var readSlotNames = []string{"fastq_r1", "fastq_r2"}

func isReadSlot(slot string) bool { return slot == "fastq_r1" || slot == "fastq_r2" }

// Stored paths outside the verified inventory stay unknown. Never stat an
// arbitrary catalogue reference outside the scanner's existing confinement.
func observeLibraryRead(path string, origin Origin) *readCandidate {
	role, family, ext := readNameParts(path)
	result := &readCandidate{Path: path, Role: role, Family: family, Extension: ext, Folder: PathKey(filepath.Dir(path)), Origin: string(origin), Availability: "unknown"}
	if origin != OriginGenerated {
		result.Origin = "lab"
	}
	return result
}
func readCandidateFromMeta(path string, origin Origin, meta confined.FileMeta) *readCandidate {
	result := observeLibraryRead(path, origin)
	if meta.IsOnlineOnly {
		result.Availability = "online_only"
		return result
	}
	if !meta.IsRegular {
		return result
	}
	result.Availability = "available"
	if id, ok := meta.CompleteID(); ok && (id.Ino != 0 || (id.Ino128 != "" && id.Ino128 != "0")) {
		identity := fmt.Sprintf("%d:%d:%s", id.Dev, id.Ino, id.Ino128)
		result.Identity = &identity
	}
	return result
}
func observedRead(path string, origin Origin, observations map[string]*readCandidate) *readCandidate {
	if f := observations[PathKey(path)]; f != nil {
		copy := *f
		copy.Path = path
		copy.Origin = "lab"
		if origin == OriginGenerated {
			copy.Origin = "generated"
		}
		return &copy
	}
	return observeLibraryRead(path, origin)
}
func (inv *mutationInventory) readObservations() map[string]*readCandidate {
	result := map[string]*readCandidate{}
	files := append([]LibraryFile(nil), inv.lib.Unassigned...)
	files = append(files, inv.lib.Unlisted...)
	for _, person := range inv.lib.People {
		files = append(files, person.Files...)
	}
	for _, file := range files {
		p := inv.locations[file.ID]
		stamp, ok := inv.stamps[file.ID]
		if p == "" || !ok {
			continue
		}
		meta := stamp.metaIdentity()
		meta.IsRegular = true
		meta.IsOnlineOnly = file.OnlineOnly || file.Status == StatusOnlineOnly
		result[PathKey(p)] = readCandidateFromMeta(p, file.Origin, meta)
	}

	return result
}

func entryReadPaths(entry *MyGenomesEntry) map[string]string {
	result := map[string]string{}
	if entry == nil {
		return result
	}
	for _, slot := range readSlotNames {
		if value := entry.PrimaryBySlot[slot]; value != "" {
			result[slot] = value
			continue
		}
		// An opaque, unresolvable saved path is retained, not used as a discovery gap.
		if value, ok := entry.Raw[slot].(string); ok && value != "" {
			if resolved := resolveCatalogPath(entry.Folder, value); resolved != "" {
				result[slot] = resolved
			} else {
				result[slot] = value
			}
		}
	}
	return result
}
func readChoiceFromPaths(paths map[string]string, observations map[string]*readCandidate) *readChoice {
	c := &readChoice{Origin: "saved_legacy"}
	if p := paths["fastq_r1"]; p != "" {
		c.R1 = observedRead(p, OriginLab, observations)
	}
	if p := paths["fastq_r2"]; p != "" {
		c.R2 = observedRead(p, OriginLab, observations)
	}
	if c.R1 == nil && c.R2 == nil {
		return nil
	}
	return c
}
func readChoicePaths(c *readChoice) map[string]string {
	result := map[string]string{}
	if c != nil {
		if c.R1 != nil {
			result["fastq_r1"] = c.R1.Path
		}
		if c.R2 != nil {
			result["fastq_r2"] = c.R2.Path
		}
	}
	return result
}
func applyEntryReadPaths(entry *MyGenomesEntry, paths map[string]string) {
	if entry.PrimaryBySlot == nil {
		entry.PrimaryBySlot = map[string]string{}
	}
	for _, slot := range readSlotNames {
		delete(entry.PrimaryBySlot, slot)
		delete(entry.Raw, slot)
		if p := paths[slot]; p != "" {
			entry.PrimaryBySlot[slot] = p
		}
	}
	entry.PrimaryByPathKey = map[string]string{}
	for slot, p := range entry.PrimaryBySlot {
		entry.PrimaryByPathKey[PathKey(p)] = slot
	}
}

// legacyRankedReadDefault preserves automatic ranking only for independent,
// usable sets. A require-choice replacement awaits the owner's policy decision.
func legacyRankedReadDefault(result readResolution, ranked []*readCandidate) readResolution {
	if result.Status != "ambiguous" || result.Reason != "multiple_sets" {
		return result
	}
	seen1, seen2 := map[string]bool{}, map[string]bool{}
	var checked []readResolution
	key := func(f *readCandidate) string {
		if f.Identity != nil {
			return "id:" + *f.Identity
		}
		return "path:" + f.Path
	}
	for _, c := range result.Candidates {
		r := checkReadChoice(c, nil)
		if r.Status != "complete_pair" && r.Status != "single_end" {
			return result
		}
		if c.R1 == nil || seen1[key(c.R1)] {
			return result
		}
		seen1[key(c.R1)] = true
		if c.R2 != nil {
			if seen2[key(c.R2)] {
				return result
			}
			seen2[key(c.R2)] = true
		}
		checked = append(checked, r)
	}
	for _, f := range ranked {
		for _, r := range checked {
			if r.Selected.R1.Path == f.Path || (r.Selected.R2 != nil && r.Selected.R2.Path == f.Path) {
				return r
			}
		}
	}
	return result
}
func chooseEntryReadDefaults(entry *MyGenomesEntry, observations map[string]*readCandidate, preferred string) {
	var files []*readCandidate
	for _, f := range entry.Files {
		if f.Role == "fastq" && !f.Hidden && !f.Archive {
			if _, excluded := entry.ExcludedPathKeys[PathKey(f.Path)]; !excluded {
				files = append(files, observedRead(f.Path, f.Origin, observations))
			}
		}
	}
	saved := readChoiceFromPaths(entryReadPaths(entry), observations)
	result := resolveReadSet(readRequest{Candidates: files, Saved: saved})
	if saved == nil {
		ranked := append([]*readCandidate{observedRead(preferred, OriginLab, observations)}, files...)
		result = legacyRankedReadDefault(result, ranked)
	}
	if result.Status == "complete_pair" || result.Status == "single_end" {
		applyEntryReadPaths(entry, readChoicePaths(result.Selected))
	}
}

// registryReadOverride returns a whole choice, or leaves every read edit
// unresolved. A partial override may retain a catalogue counterpart only when
// the normal mate-name rules establish that relationship.
func registryReadOverride(catalog map[string]string, edits map[string]string, pathsByID map[string]string) (map[string]string, bool, bool) {
	incoming := map[string]string{}
	supplied := 0
	for _, slot := range readSlotNames {
		if fid, ok := edits[slot]; ok {
			supplied++
			if fid == "" {
				incoming[slot] = ""
				continue
			}
			p := pathsByID[fid]
			if p == "" {
				return nil, true, true
			}
			incoming[slot] = p
		}
	}
	if supplied == 0 {
		return nil, false, false
	}
	if supplied == 2 {
		return incoming, true, false
	}
	for slot, p := range incoming {
		other := fastqMateSlot(slot)
		if catalog[other] == "" {
			return incoming, true, false
		}
		if p == "" {
			return map[string]string{other: catalog[other]}, true, false
		}
		anchor := observeLibraryRead(p, OriginLab)
		mate := observeLibraryRead(catalog[other], OriginLab)
		// Compatibility is a name/identity question, distinct from availability.
		anchor.Availability = "available"
		mate.Availability = "available"
		c := &readChoice{Origin: "saved_legacy", R1: anchor}
		if slot == "fastq_r2" {
			c.R1 = nil
			c.R2 = anchor
		}
		result := resolveReadSet(readRequest{Candidates: []*readCandidate{mate}, Explicit: c})
		if result.Status != "complete_pair" {
			return nil, true, true
		}
		return readChoicePaths(result.Selected), true, false
	}
	return nil, true, true
}

// restoreRegistryReadDefaults fills only still-empty slots. Held mates are part
// of the same proposal; a missing/conflicting mate leaves the proposal pending.
func restoreRegistryReadDefaults(catalog map[string]string, current map[string]string, held *RemovedPrimaryRecord, fileID string, pathsByID map[string]string) (map[string]string, bool) {
	effective := map[string]string{}
	for slot, p := range catalog {
		effective[slot] = p
	}
	if paths, supplied, conflict := registryReadOverride(effective, current, pathsByID); supplied {
		if conflict {
			return current, true
		}
		effective = paths
	}
	proposed := map[string]string{}
	for _, slot := range held.Slots {
		if isReadSlot(slot) && effective[slot] == "" {
			proposed[slot] = fileID
		}
	}
	if len(proposed) == 0 {
		return current, false
	}
	for slot, fid := range held.Mate {
		if !isReadSlot(slot) {
			continue
		}
		if _, exists := proposed[slot]; exists {
			continue
		}
		heldPath := pathsByID[fid]
		if heldPath == "" {
			return current, true
		}
		if effective[slot] == "" || PathKey(effective[slot]) == PathKey(heldPath) {
			proposed[slot] = fid
		}
	}
	paths, _, conflict := registryReadOverride(effective, proposed, pathsByID)
	if conflict {
		return current, true
	}
	result := map[string]string{}
	for slot, fid := range current {
		if !isReadSlot(slot) {
			result[slot] = fid
		}
	}
	for slot, p := range paths {
		if p == "" {
			continue
		}
		id := PathID(p)
		for fid, known := range pathsByID {
			if PathKey(known) == PathKey(p) {
				id = fid
				break
			}
		}
		result[slot] = id
	}
	return result, false
}

func clearPendingReadRestores(reg *RegistryFile, personID string) bool {
	changed := false
	for fid, visibility := range reg.Visibility {
		held := visibility.Primary
		if visibility.Hidden || held == nil || held.PersonID != personID {
			continue
		}
		copy := *held
		copy.Slots = nil
		for _, slot := range held.Slots {
			if !isReadSlot(slot) {
				copy.Slots = append(copy.Slots, slot)
			}
		}
		if len(copy.Slots) == len(held.Slots) {
			continue
		}
		changed = true
		if len(copy.Slots) == 0 {
			visibility.Primary = nil
		} else {
			copy.Mate = nil
			visibility.Primary = &copy
		}
		reg.Visibility[fid] = visibility
	}
	return changed
}
