package jobs

import (
	"encoding/json"
	"net/http"
)

// lookupQueryVariants is the one lookup whose reply has a closed schema.
const lookupQueryVariants = "query_variants"

// LookupResult is a read-only lookup reply: *VariantPage for query_variants,
// LookupDocument for the others.
type LookupResult interface{ lookupResult() }

// LookupDocument is a manifest or report that isn't fully validated.
type LookupDocument map[string]any

func (LookupDocument) lookupResult() {}
func (*VariantPage) lookupResult()   {}

func parseLookupResponse(name string, raw []byte) (LookupResult, error) {
	if name == lookupQueryVariants {
		if page, ok := parseVariantPage(raw); ok {
			return page, nil
		}
	} else {
		var document LookupDocument
		if json.Unmarshal(raw, &document) == nil && document != nil {
			return document, nil
		}
	}
	return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid lookup result from preflight."}
}

// parseVariantPage closes the page envelope. Rows stay open objects, because
// their columns depend on the table and the query. Each field is decoded from
// its own raw value: json.Unmarshal into the struct would also accept keys in
// another case, and would merge the rows of a repeated key.
func parseVariantPage(raw []byte) (*VariantPage, bool) {
	var fields map[string]json.RawMessage
	if json.Unmarshal(raw, &fields) != nil {
		return nil, false
	}
	page := &VariantPage{}
	var path *string
	required := map[string]any{"path": &path, "rows": &page.Rows, "next_cursor": &page.NextCursor}
	for key, target := range required {
		value, ok := fields[key]
		if !ok || json.Unmarshal(value, target) != nil {
			return nil, false
		}
	}
	known := len(required)
	if value, ok := fields["disclaimer"]; ok {
		known++
		if json.Unmarshal(value, &page.Disclaimer) != nil || page.Disclaimer == nil {
			return nil, false
		}
	}
	if len(fields) != known || path == nil || page.Rows == nil {
		return nil, false
	}
	for _, row := range page.Rows {
		if row == nil {
			return nil, false
		}
	}
	page.Path = *path
	return page, true
}
