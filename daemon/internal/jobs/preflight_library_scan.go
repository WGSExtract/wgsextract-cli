package jobs

import (
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"strings"
)

// LibraryScanPlan is a validated scan plan with the file fingerprints kept for
// a later import. Only the embedded result is a public response.
type LibraryScanPlan struct {
	LibraryScanResult
	Fingerprints map[string]string `json:"-"`
}

type scanField struct{ definition, field string }

// The response schema's literals and minimums for the closed scan and import
// definitions. A test compares them with the checked-in schema.
var (
	scanEnums = map[scanField][]string{
		{"LibraryScanFile", "origin"}:        {"lab", "generated"},
		{"LibraryScanProposal", "kind"}:      {"genome", "microarray"},
		{"LibraryScanLimited", "reason"}:     {"depth", "entries", "files"},
		{"LibraryScanResult", "layout"}:      {"auto", "single-tester", "multi-tester", "subfolders-per-tester"},
		{"LibraryScanResult", "origin_mode"}: {"auto", "top-lab-subfolders-generated", "mixed"},
		{"LibraryScanResult", "depth"}:       {"quick", "deep"},
	}
	scanMinimums = map[scanField]float64{
		{"LibraryScanFile", "id"}:              0,
		{"LibraryScanResult", "skipped_links"}: 1,
	}
)

// DecodeLibraryScanPlan decodes a complete helper plan, including its private
// fingerprints.
func DecodeLibraryScanPlan(raw json.RawMessage) (*LibraryScanPlan, error) {
	fields, err := scanObject(raw)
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
	if err := decodeScanFields(fields, reflect.ValueOf(&plan.LibraryScanResult).Elem()); err != nil {
		return nil, err
	}
	return plan, nil
}

// DecodeLibraryScanMeta starts a streamed plan, whose proposals, files and
// fingerprints arrive in later events.
func DecodeLibraryScanMeta(raw json.RawMessage) (*LibraryScanPlan, error) {
	fields, err := scanObject(raw)
	if err != nil {
		return nil, err
	}
	fields["entries"] = json.RawMessage("[]")
	fields["singlets"] = json.RawMessage("[]")
	delete(fields, "fingerprints")
	plan := &LibraryScanPlan{Fingerprints: map[string]string{}}
	if err := decodeScanFields(fields, reflect.ValueOf(&plan.LibraryScanResult).Elem()); err != nil {
		return nil, err
	}
	return plan, nil
}

// DecodeLibraryScanProgress decodes the helper's progress counts.
func DecodeLibraryScanProgress(raw json.RawMessage) (*LibraryScanProgress, error) {
	progress := &LibraryScanProgress{}
	if err := decodeScanValue(raw, reflect.ValueOf(progress).Elem()); err != nil {
		return nil, err
	}
	return progress, nil
}

func decodeLibraryImportItems(raw json.RawMessage) ([]LibraryImportItem, error) {
	var items []LibraryImportItem
	if err := decodeScanValue(raw, reflect.ValueOf(&items).Elem()); err != nil {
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
	fields, err := scanObject(raw)
	if err != nil {
		return err
	}
	if _, ok := fields["files"]; !ok {
		fields["files"] = json.RawMessage("[]")
	}
	var proposal LibraryScanProposal
	if err := decodeScanFields(fields, reflect.ValueOf(&proposal).Elem()); err != nil {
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
	if err := decodeScanValue(files, reflect.ValueOf(&chunk).Elem()); err != nil {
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

func scanObject(raw json.RawMessage) (map[string]json.RawMessage, error) {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		return nil, err
	}
	if fields == nil {
		return nil, errors.New("expected an object")
	}
	return fields, nil
}

// decodeScanFields decodes a closed response object. The generated struct tags
// carry the schema's properties and requiredness: a field without omitempty is
// required, and other fields are refused.
func decodeScanFields(fields map[string]json.RawMessage, target reflect.Value) error {
	typ := target.Type()
	known := 0
	for i := range typ.NumField() {
		name, options, _ := strings.Cut(typ.Field(i).Tag.Get("json"), ",")
		raw, ok := fields[name]
		if !ok {
			if options == "omitempty" {
				continue
			}
			return fmt.Errorf("%s missing %s", typ.Name(), name)
		}
		known++
		field := target.Field(i)
		if err := decodeScanValue(raw, field); err != nil {
			return fmt.Errorf("%s.%s: %w", typ.Name(), name, err)
		}
		key := scanField{typ.Name(), name}
		field = reflect.Indirect(field)
		if allowed, ok := scanEnums[key]; ok && !slices.Contains(allowed, field.String()) {
			return fmt.Errorf("%s.%s: unknown value %q", typ.Name(), name, field.String())
		}
		if minimum, ok := scanMinimums[key]; ok && field.Float() < minimum {
			return fmt.Errorf("%s.%s: below %v", typ.Name(), name, minimum)
		}
	}
	if known != len(fields) {
		return fmt.Errorf("%s has unknown fields", typ.Name())
	}
	return nil
}

func decodeScanValue(raw json.RawMessage, target reflect.Value) error {
	switch target.Kind() {
	case reflect.Pointer:
		target.Set(reflect.New(target.Type().Elem()))
		return decodeScanValue(raw, target.Elem())
	case reflect.Struct:
		fields, err := scanObject(raw)
		if err != nil {
			return err
		}
		return decodeScanFields(fields, target)
	case reflect.Slice:
		var items []json.RawMessage
		if err := json.Unmarshal(raw, &items); err != nil {
			return err
		}
		if items == nil {
			return errors.New("expected an array")
		}
		target.Set(reflect.MakeSlice(target.Type(), len(items), len(items)))
		for i, item := range items {
			if err := decodeScanValue(item, target.Index(i)); err != nil {
				return err
			}
		}
		return nil
	case reflect.Float64:
		// Every number in these definitions is an integer kept as float64.
		number, ok := diskEstimateInteger(raw)
		if !ok {
			return errors.New("expected an integer")
		}
		target.SetFloat(number)
		return nil
	default:
		if string(raw) == "null" {
			return errors.New("unexpected null")
		}
		return json.Unmarshal(raw, target.Addr().Interface())
	}
}
