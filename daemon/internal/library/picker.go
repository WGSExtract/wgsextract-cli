package library

import (
	"path/filepath"
	"strings"
)

// PickerCandidate is a visible record, not proof that either path exists.
type PickerCandidate struct {
	PersonID string
	FileID   string
	Location string
}

// PickerVersion excludes stale, incomplete and invalidated desktop snapshots.
// A picker lookup must never start a scan or inspect file contents.
func (s *Service) PickerVersion() string {
	s.cache.mu.Lock()
	defer s.cache.mu.Unlock()
	snap := s.cache.lastDesktopSnapshot
	if snap == nil || snap.Truncated || s.cache.lastBuiltGen != s.cache.invalidationGen {
		return ""
	}
	return snap.Version
}

// PickerCandidates only narrows the set for live identity checks. Exact and
// separator-only matches already have precedence in the picker.
func (s *Service) PickerCandidates(version, path, personID string) []PickerCandidate {
	s.cache.mu.Lock()
	snap := s.cache.lastDesktopSnapshot
	s.cache.mu.Unlock()
	if version == "" || snap == nil || snap.Version != version || snap.Truncated {
		return nil
	}
	var candidates []PickerCandidate
	collect := func(owner string, files []LibraryFile) bool {
		for _, f := range files {
			location := filepath.FromSlash(f.Location)
			if location == path {
				return false
			}
			if strings.EqualFold(location, path) {
				candidates = append(candidates, PickerCandidate{owner, f.ID, location})
			}
		}
		return true
	}
	for _, p := range snap.People {
		if (personID == "" || p.ID == personID) && !collect(p.ID, p.Files) {
			return nil
		}
	}
	if personID == "" && !collect("", snap.Unassigned) {
		return nil
	}
	return candidates
}
