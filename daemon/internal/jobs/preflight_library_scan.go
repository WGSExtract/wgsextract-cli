package jobs

import (
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
)

// LibraryScanPlan is a validated scan plan with the file fingerprints kept for
// a later import. Only the embedded result is a public response.
type LibraryScanPlan struct {
	LibraryScanResult
	Fingerprints map[string]string `json:"-"`
}

// The response schema's literals and minimums for the closed scan and import
// definitions. A test compares them with the checked-in schema.
var (
	scanEnums = map[responseField][]string{
		{"LibraryScanFile", "origin"}:        {"lab", "generated"},
		{"LibraryScanProposal", "kind"}:      {"genome", "microarray"},
		{"LibraryScanLimited", "reason"}:     {"depth", "entries", "files"},
		{"LibraryScanResult", "layout"}:      {"auto", "single-tester", "multi-tester", "subfolders-per-tester"},
		{"LibraryScanResult", "origin_mode"}: {"auto", "top-lab-subfolders-generated", "mixed"},
		{"LibraryScanResult", "depth"}:       {"quick", "deep"},
	}
	scanMinimums = map[responseField]float64{
		{"LibraryScanFile", "id"}:              0,
		{"LibraryScanResult", "skipped_links"}: 1,
	}
)

// DecodeLibraryScanPlan decodes a complete helper plan, including its private
// fingerprints.
func DecodeLibraryScanPlan(raw json.RawMessage) (*LibraryScanPlan, error) {
	fields, err := responseObject(raw)
	if err != nil {
		return nil, err
	}
	plan := &LibraryScanPlan{Fingerprints: map[string]string{}}
	if fingerprints, ok := fields["fingerprints"]; ok {
		if err := plan.addFingerprints(fingerprints); err != nil {
			return nil, err
		}
		delete(fields, "fingerprints")
	}
	if err := decodeResponseFields(fields, reflect.ValueOf(&plan.LibraryScanResult).Elem()); err != nil {
		return nil, err
	}
	return plan, nil
}

// DecodeLibraryScanMeta starts a streamed plan, whose proposals, files and
// fingerprints arrive in later events.
func DecodeLibraryScanMeta(raw json.RawMessage) (*LibraryScanPlan, error) {
	fields, err := responseObject(raw)
	if err != nil {
		return nil, err
	}
	fields["entries"] = json.RawMessage("[]")
	fields["singlets"] = json.RawMessage("[]")
	delete(fields, "fingerprints")
	plan := &LibraryScanPlan{Fingerprints: map[string]string{}}
	if err := decodeResponseFields(fields, reflect.ValueOf(&plan.LibraryScanResult).Elem()); err != nil {
		return nil, err
	}
	return plan, nil
}

// DecodeLibraryScanProgress decodes the helper's progress counts.
func DecodeLibraryScanProgress(raw json.RawMessage) (*LibraryScanProgress, error) {
	progress := &LibraryScanProgress{}
	if err := decodeResponseValue(raw, reflect.ValueOf(progress).Elem()); err != nil {
		return nil, err
	}
	return progress, nil
}

func decodeLibraryImportItems(raw json.RawMessage) ([]LibraryImportItem, error) {
	var items []LibraryImportItem
	if err := decodeResponseValue(raw, reflect.ValueOf(&items).Elem()); err != nil {
		return nil, err
	}
	return items, nil
}

func (p *LibraryScanPlan) section(name string) (*[]LibraryScanProposal, error) {
	switch name {
	case "entries":
		return &p.Entries, nil
	case "singlets":
		return &p.Singlets, nil
	}
	return nil, fmt.Errorf("unknown scan plan section %q", name)
}

// AddProposal appends a streamed proposal; its files follow in AddFiles calls.
func (p *LibraryScanPlan) AddProposal(section string, raw json.RawMessage) error {
	proposals, err := p.section(section)
	if err != nil {
		return err
	}
	fields, err := responseObject(raw)
	if err != nil {
		return err
	}
	if _, ok := fields["files"]; !ok {
		fields["files"] = json.RawMessage("[]")
	}
	var proposal LibraryScanProposal
	if err := decodeResponseFields(fields, reflect.ValueOf(&proposal).Elem()); err != nil {
		return err
	}
	*proposals = append(*proposals, proposal)
	return nil
}

// AddFiles appends one streamed chunk of a proposal's files and their fingerprints.
func (p *LibraryScanPlan) AddFiles(section string, index int, files, fingerprints json.RawMessage) error {
	proposals, err := p.section(section)
	if err != nil {
		return err
	}
	if index < 0 || index >= len(*proposals) {
		return fmt.Errorf("scan plan files name unknown proposal %d", index)
	}
	var chunk []LibraryScanFile
	if err := decodeResponseValue(files, reflect.ValueOf(&chunk).Elem()); err != nil {
		return err
	}
	proposal := &(*proposals)[index]
	proposal.Files = append(proposal.Files, chunk...)
	if len(fingerprints) == 0 {
		return nil
	}
	return p.addFingerprints(fingerprints)
}

func (p *LibraryScanPlan) addFingerprints(raw json.RawMessage) error {
	var fingerprints map[string]*string
	if err := json.Unmarshal(raw, &fingerprints); err != nil || fingerprints == nil {
		return errors.New("scan plan fingerprints must be an object of strings")
	}
	for id, fingerprint := range fingerprints {
		if fingerprint == nil {
			return errors.New("scan plan fingerprints must be an object of strings")
		}
		p.Fingerprints[id] = *fingerprint
	}
	return nil
}
