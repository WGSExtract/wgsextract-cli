package classic

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"strconv"
	"strings"
)

const (
	// MaxTransformInputBytes bounds raw stdout JSON fed into built-in Classic transforms.
	MaxTransformInputBytes = 16 << 20 // 16 MiB
)

// TransformSpec identifies a built-in Classic UI transform module and export.
type TransformSpec struct {
	Module string `json:"module"`
	Export string `json:"export"`
}

// BuiltinTransforms returns the complete list of supported Classic UI built-in transforms.
func BuiltinTransforms() []TransformSpec {
	return []TransformSpec{
		{Module: "transforms/coverage-status.mjs", Export: "values"},
		{Module: "transforms/mygenomes.mjs", Export: "entries"},
		{Module: "transforms/mygenomes.mjs", Export: "files"},
		{Module: "transforms/mygenomes.mjs", Export: "proposals"},
		{Module: "transforms/reference-genomes.mjs", Export: "options"},
		{Module: "transforms/reference-genomes.mjs", Export: "items"},
		{Module: "transforms/reference-data.mjs", Export: "items"},
		{Module: "transforms/tools.mjs", Export: "items"},
		{Module: "transforms/tools.mjs", Export: "toolStatus"},
		{Module: "transforms/tools.mjs", Export: "provenance"},
	}
}

func normalizeModuleName(module string) string {
	cleaned := strings.ReplaceAll(strings.TrimSpace(module), "\\", "/")
	cleaned = strings.TrimPrefix(cleaned, "./")
	return cleaned
}

// HasBuiltinTransform reports whether (module, export) is handled natively in Go.
func HasBuiltinTransform(module, export string) bool {
	norm := normalizeModuleName(module)
	for _, spec := range BuiltinTransforms() {
		if spec.Module == norm && spec.Export == export {
			return true
		}
	}
	return false
}

// ApplyTransform decodes raw JSON stdout (bounded to MaxTransformInputBytes) and executes
// the matching built-in Classic UI transform.
func ApplyTransform(sourcePath, module, export string, stdout []byte) (map[string]any, error) {
	return ApplyTransformWithToolsStorage(sourcePath, module, export, stdout, nil)
}

// ToolsStorageFunc returns the "Tools storage" fact for a `tools list` tool list, as ToolsStorage does.
type ToolsStorageFunc func(tools []map[string]any) string

// ApplyTransformWithToolsStorage is ApplyTransform, except that the tools.mjs items export
// takes its "Tools storage" fact from toolsStorage (nil: ToolsStorage walks the tool folders).
func ApplyTransformWithToolsStorage(sourcePath, module, export string, stdout []byte, toolsStorage ToolsStorageFunc) (map[string]any, error) {
	if len(stdout) > MaxTransformInputBytes {
		return nil, fmt.Errorf("Data source %s output exceeds %d byte limit.", sourcePath, MaxTransformInputBytes)
	}
	norm := normalizeModuleName(module)
	if norm == "" || export == "" {
		return nil, fmt.Errorf("Data source %s transform needs a module and an export.", sourcePath)
	}
	if !HasBuiltinTransform(norm, export) {
		return nil, fmt.Errorf("Data source transform %s has no function %s.", module, export)
	}

	rawValue, err := decodeBoundedJSON(stdout)
	if err != nil {
		return nil, fmt.Errorf("Data source %s did not print valid JSON: %w", sourcePath, err)
	}

	// tools.mjs provenance takes a JSON string array of tool names rather than a document object.
	if norm == "transforms/tools.mjs" && export == "provenance" {
		arr, ok := rawValue.([]any)
		if !ok {
			return nil, errors.New("tools provenance transform expects a JSON array of tool names")
		}
		names := make([]string, 0, len(arr))
		for _, item := range arr {
			if s, ok := item.(string); ok {
				names = append(names, s)
			} else {
				names = append(names, asScalarString(item))
			}
		}
		return ToolsProvenance(names), nil
	}

	doc := asMap(rawValue)
	switch norm {
	case "transforms/coverage-status.mjs":
		return CoverageStatusValues(doc)
	case "transforms/mygenomes.mjs":
		switch export {
		case "entries":
			return MyGenomesEntries(doc)
		case "files":
			return MyGenomesFiles(doc)
		case "proposals":
			return MyGenomesProposals(doc)
		}
	case "transforms/reference-genomes.mjs":
		switch export {
		case "options":
			return ReferenceGenomesOptions(doc)
		case "items":
			return ReferenceGenomesItems(doc)
		}
	case "transforms/reference-data.mjs":
		return ReferenceDataItems(doc)
	case "transforms/tools.mjs":
		switch export {
		case "items":
			return ToolsItemsWithStorage(doc, toolsStorage)
		case "toolStatus":
			return ToolsToolStatus(doc)
		}
	}
	return nil, fmt.Errorf("Data source transform %s has no function %s.", module, export)
}

func decodeBoundedJSON(data []byte) (any, error) {
	trimmed := bytes.TrimSpace(data)
	if len(trimmed) == 0 {
		return nil, errors.New("empty JSON input")
	}
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	dec.UseNumber()
	var val any
	if err := dec.Decode(&val); err != nil {
		return nil, err
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		return nil, errors.New("unexpected trailing tokens after JSON value")
	}
	return val, nil
}

// Shared JSON value coercion & sorting helpers.

func asMap(v any) map[string]any {
	if v == nil {
		return nil
	}
	m, _ := v.(map[string]any)
	return m
}

func asSlice(v any) []any {
	if v == nil {
		return nil
	}
	s, _ := v.([]any)
	return s
}

func asString(v any) string {
	if v == nil {
		return ""
	}
	s, _ := v.(string)
	return s
}

func asScalarString(v any) string {
	switch x := v.(type) {
	case nil:
		return ""
	case string:
		return x
	case json.Number:
		return x.String()
	case bool:
		return strconv.FormatBool(x)
	case int:
		return strconv.Itoa(x)
	case int64:
		return strconv.FormatInt(x, 10)
	case float64:
		return strconv.FormatFloat(x, 'f', -1, 64)
	default:
		return fmt.Sprint(x)
	}
}

func scalarOrDefault(v any, def string) string {
	if v == nil {
		return def
	}
	return asScalarString(v)
}

func tryFloat64(v any) (float64, bool) {
	switch x := v.(type) {
	case json.Number:
		f, err := x.Float64()
		return f, err == nil
	case float64:
		return x, true
	case float32:
		return float64(x), true
	case int:
		return float64(x), true
	case int64:
		return float64(x), true
	case uint64:
		return float64(x), true
	case string:
		trimmed := strings.TrimSpace(x)
		if trimmed == "" {
			return 0, false
		}
		f, err := strconv.ParseFloat(trimmed, 64)
		return f, err == nil
	default:
		return 0, false
	}
}

func asFloat64(v any) float64 {
	f, ok := tryFloat64(v)
	if !ok || math.IsNaN(f) || math.IsInf(f, 0) {
		return 0
	}
	return f
}

func isTruthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case string:
		return x != ""
	case json.Number:
		f, err := x.Float64()
		return err == nil && f != 0 && !math.IsNaN(f)
	case int:
		return x != 0
	case int64:
		return x != 0
	case float64:
		return x != 0 && !math.IsNaN(x)
	default:
		return true
	}
}

func compareEnBase(a, b string) int {
	al := strings.ToLower(a)
	bl := strings.ToLower(b)
	if al < bl {
		return -1
	}
	if al > bl {
		return 1
	}
	return 0
}
