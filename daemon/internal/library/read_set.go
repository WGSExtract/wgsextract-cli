package library

import "sort"

// Read-set observations follow tests/fixtures/read_set/resolution.json. The
// resolver does no filesystem access and never changes a saved choice in place.
type readCandidate struct {
	Path         string  `json:"path"`
	Role         string  `json:"role"`
	Family       string  `json:"family"`
	Folder       string  `json:"folder"`
	Extension    string  `json:"extension"`
	Origin       string  `json:"origin"`
	Availability string  `json:"availability"`
	Identity     *string `json:"identity"`
	Size         int64   `json:"size"`
}
type readChoice struct {
	R1, R2 *readCandidate
	Origin string
}
type readRequest struct {
	Candidates      []*readCandidate
	Saved, Explicit *readChoice
	Excluded        map[string]bool
}
type readResolution struct {
	Status, Reason          string
	Selected                *readChoice
	Candidates, Suggestions []*readChoice
	Warnings                []string
}

func sameReadFile(a, b *readCandidate) bool {
	if a == nil || b == nil {
		return a == b
	}
	return a.Path == b.Path || (a.Identity != nil && b.Identity != nil && *a.Identity == *b.Identity)
}
func uniqueReadChoices(choices []*readChoice) []*readChoice {
	var result []*readChoice
	for _, c := range choices {
		found := false
		for _, old := range result {
			if sameReadFile(c.R1, old.R1) && sameReadFile(c.R2, old.R2) {
				found = true
				break
			}
		}
		if !found {
			result = append(result, c)
		}
	}
	return result
}
func checkReadChoice(c *readChoice, excluded map[string]bool) readResolution {
	if c.R1 == nil && c.R2 == nil {
		return readResolution{Status: "none"}
	}
	if c.R1 != nil && excluded[c.R1.Path] {
		return readResolution{Status: "missing_mate", Reason: "r1_excluded", Selected: &readChoice{nil, c.R2, c.Origin}}
	}
	if c.R2 != nil && excluded[c.R2.Path] {
		return readResolution{Status: "missing_mate", Reason: "r2_excluded", Selected: c}
	}
	for _, f := range []*readCandidate{c.R1, c.R2} {
		if f != nil && f.Availability != "available" {
			return readResolution{Status: "unavailable", Reason: "input_unavailable", Selected: c}
		}
	}
	if c.R1 != nil && c.R2 != nil {
		if sameReadFile(c.R1, c.R2) {
			return readResolution{Status: "invalid", Reason: "same_file", Selected: c}
		}
		for _, f := range []*readCandidate{c.R1, c.R2} {
			if f.Role == "alignment" || f.Role == "pacbio_reads" {
				return readResolution{Status: "invalid", Reason: "paired_alignment_input", Selected: c}
			}
		}
		result := readResolution{Status: "complete_pair", Selected: c}
		if c.R1.Identity == nil || c.R2.Identity == nil {
			result.Warnings = append(result.Warnings, "identity_unverified")
		}
		if c.R1.Family != c.R2.Family || c.R1.Role != "r1" || c.R2.Role != "r2" {
			result.Warnings = append(result.Warnings, "names_unverified")
		}
		return result
	}
	if c.R1 != nil {
		return readResolution{Status: "single_end", Selected: c}
	}
	return readResolution{Status: "missing_mate", Reason: "r1_missing", Selected: c}
}
func anchoredReadChoice(c *readChoice, inventory []*readCandidate, excluded map[string]bool) readResolution {
	checked := checkReadChoice(c, excluded)
	if checked.Reason == "r1_excluded" {
		result := anchoredReadChoice(checked.Selected, inventory, excluded)
		if result.Reason == "r1_missing" {
			result.Reason = "r1_excluded"
		}
		return result
	}
	if (checked.Status != "single_end" && checked.Status != "missing_mate") || checked.Reason == "r2_excluded" {
		return checked
	}
	anchor := c.R1
	expected, other := "r1", "r2"
	if anchor == nil {
		anchor = c.R2
		expected, other = "r2", "r1"
	}
	if anchor == nil || anchor.Role != expected {
		return checked
	}
	var matches, local []*readCandidate
	for _, f := range inventory {
		if f.Role == other && f.Family == anchor.Family {
			matches = append(matches, f)
			if f.Folder == anchor.Folder {
				local = append(local, f)
			}
		}
	}
	paired := func(files []*readCandidate) []*readChoice {
		var choices []*readChoice
		for _, f := range files {
			pair := &readChoice{anchor, f, c.Origin}
			if c.R1 == nil {
				pair = &readChoice{f, anchor, c.Origin}
			}
			choices = append(choices, pair)
		}
		return uniqueReadChoices(choices)
	}
	if len(local) == 0 {
		checked.Suggestions = paired(matches)
		if len(checked.Suggestions) > 0 && checked.Status == "missing_mate" {
			checked.Reason = "confirm_cross_folder"
		}
		return checked
	}
	var sameExtension []*readCandidate
	for _, f := range local {
		if f.Extension == anchor.Extension {
			sameExtension = append(sameExtension, f)
		}
	}
	if len(sameExtension) > 0 {
		local = sameExtension
	}
	pairs := paired(local)
	if len(pairs) != 1 {
		return readResolution{Status: "ambiguous", Reason: "multiple_mates", Candidates: pairs}
	}
	return checkReadChoice(pairs[0], excluded)
}
func choicesOfReadResolution(r readResolution) []*readChoice {
	if len(r.Candidates) > 0 {
		return r.Candidates
	}
	if r.Selected != nil {
		return []*readChoice{r.Selected}
	}
	return nil
}
func resolveReadSet(req readRequest) readResolution {
	var inventory []*readCandidate
	for _, f := range req.Candidates {
		if !req.Excluded[f.Path] {
			inventory = append(inventory, f)
		}
	}
	sort.SliceStable(inventory, func(i, j int) bool { return inventory[i].Path < inventory[j].Path })
	if req.Explicit != nil {
		return anchoredReadChoice(req.Explicit, inventory, nil)
	}
	if req.Saved != nil {
		for _, f := range []*readCandidate{req.Saved.R1, req.Saved.R2} {
			if f != nil && !req.Excluded[f.Path] {
				return anchoredReadChoice(req.Saved, inventory, req.Excluded)
			}
		}
	}
	var lab []*readCandidate
	for _, f := range inventory {
		if f.Origin == "lab" {
			lab = append(lab, f)
		}
	}
	if len(lab) > 0 {
		inventory = lab
	}
	if len(inventory) == 0 {
		return readResolution{Status: "none"}
	}
	var resolutions []readResolution
	var pairedR1, pairedR2 []*readCandidate
	groups := numericRepeatGroups{}
	for i, f := range inventory {
		groups.add(i, f.Folder, f.Family, f.Role, f.Extension)
	}
	repeats := groups.mates()
	for i, f := range inventory {
		if f.Role != "r2" {
			choice := &readChoice{R1: f, Origin: "inferred"}
			if j, ok := repeats[i]; ok {
				choice.R2 = inventory[j]
			}
			result := anchoredReadChoice(choice, inventory, req.Excluded)
			resolutions = append(resolutions, result)
			for _, c := range choicesOfReadResolution(result) {
				if c.R1 != nil && c.R2 != nil {
					pairedR1 = append(pairedR1, c.R1)
					pairedR2 = append(pairedR2, c.R2)
				}
			}
		}
	}
	represented := func(f *readCandidate, used []*readCandidate) bool {
		for _, u := range used {
			if sameReadFile(f, u) {
				return true
			}
		}
		return false
	}
	filtered := resolutions[:0]
	for _, r := range resolutions {
		if r.Selected != nil && r.Selected.R1 != nil && r.Selected.R2 == nil && represented(r.Selected.R1, pairedR1) {
			continue
		}
		filtered = append(filtered, r)
	}
	resolutions = filtered
	for _, f := range inventory {
		if f.Role == "r2" && !represented(f, pairedR2) {
			resolutions = append(resolutions, checkReadChoice(&readChoice{R2: f, Origin: "inferred"}, req.Excluded))
		}
	}
	var choices, suggestions []*readChoice
	ambiguous := false
	for _, r := range resolutions {
		choices = append(choices, choicesOfReadResolution(r)...)
		suggestions = append(suggestions, r.Suggestions...)
		ambiguous = ambiguous || r.Status == "ambiguous"
	}
	choices = uniqueReadChoices(choices)
	if len(choices) != 1 || ambiguous {
		return readResolution{Status: "ambiguous", Reason: "multiple_sets", Candidates: choices, Suggestions: uniqueReadChoices(suggestions)}
	}
	for _, r := range resolutions {
		if r.Selected == choices[0] {
			return r
		}
	}
	return checkReadChoice(choices[0], req.Excluded)
}
