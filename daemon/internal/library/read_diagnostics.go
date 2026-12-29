package library

// usableReadSets includes choices from every origin tier for explanations only.
// It never changes selection priority or reads the filesystem.
func usableReadSets(files []*readCandidate) []*readChoice {
	var choices []*readChoice
	for _, origin := range []string{"lab", "generated"} {
		var tier []*readCandidate
		for _, f := range files {
			if f.Origin == origin {
				tier = append(tier, f)
			}
		}
		result := resolveReadSet(readRequest{Candidates: tier})
		candidates := result.Candidates
		if len(candidates) == 0 && result.Selected != nil {
			candidates = []*readChoice{result.Selected}
		}
		for _, choice := range candidates {
			r := checkReadChoice(choice, nil)
			if r.Status == "complete_pair" || r.Status == "single_end" {
				choices = append(choices, choice)
			}
		}
	}
	return uniqueReadChoices(choices)
}

func describeReadSelection(files []*readCandidate, result readResolution, choice string) *LibraryReadDiagnostics {
	if result.Status == "none" {
		return nil
	}
	d := &LibraryReadDiagnostics{Status: result.Status, Choice: choice, Selected: []string{}, Warnings: append([]string{}, result.Warnings...)}
	if result.Selected != nil {
		for _, f := range []*readCandidate{result.Selected.R1, result.Selected.R2} {
			if f != nil {
				d.Selected = append(d.Selected, f.Path)
			}
		}
		for _, other := range usableReadSets(files) {
			for _, file := range []*readCandidate{other.R1, other.R2} {
				if file != nil && !sameReadFile(file, result.Selected.R1) && !sameReadFile(file, result.Selected.R2) {
					d.AlternativeSets++
					break
				}
			}
		}
	} else if len(result.Candidates) > 0 {
		d.PacbioAmbiguity = true
		for _, candidate := range result.Candidates {
			if candidate.R1 == nil || candidate.R1.Role != "pacbio_reads" {
				d.PacbioAmbiguity = false
				break
			}
		}
	}
	return d
}

func applyReadDiagnostics(person *LibraryPerson, entry *MyGenomesEntry, reg *RegistryFile, locations map[string]string, stamps map[string]FileStamp) {
	var files []*readCandidate
	observations := map[string]*readCandidate{}
	saved := entryReadPaths(entry)
	for _, file := range person.Files {
		path := locations[file.ID]
		if path == "" {
			continue
		}
		f := observeLibraryRead(path, file.Origin)
		if stamp, ok := stamps[file.ID]; ok {
			meta := stamp.metaIdentity()
			meta.IsRegular = true
			meta.Size = file.SizeBytes
			meta.IsOnlineOnly = file.OnlineOnly || file.Status == StatusOnlineOnly
			f = readCandidateFromMeta(path, file.Origin, meta)
		}
		observations[PathKey(path)] = f
		if file.Kind == KindFASTQ || f.Role == "pacbio_reads" {
			files = append(files, f)
		}
	}
	if reg != nil {
		if edit, ok := reg.People[person.ID]; ok {
			paths, supplied, conflict := registryReadOverride(saved, edit.Primary, locations)
			if supplied && !conflict {
				saved = paths
			}
		}
	}
	if entry != nil {
		for slot, path := range saved {
			if _, excluded := entry.ExcludedPathKeys[PathKey(path)]; excluded {
				delete(saved, slot)
			}
		}
	}
	savedChoice := readChoiceFromPaths(saved, observations)
	choice := "default"
	if savedChoice == nil {
		choice = "automatic"
	}
	result := resolveReadSet(readRequest{Candidates: files, Saved: savedChoice})
	person.ReadDiagnostics = describeReadSelection(files, result, choice)
}
