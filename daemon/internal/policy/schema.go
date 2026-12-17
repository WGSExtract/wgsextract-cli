package policy

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"unicode/utf8"
)

type schemaTypeList []string

func (t *schemaTypeList) UnmarshalJSON(data []byte) error {
	trimmed := bytes.TrimSpace(data)
	if len(trimmed) == 0 {
		return fmt.Errorf("empty schema type")
	}
	if trimmed[0] == '"' {
		var single string
		if err := json.Unmarshal(trimmed, &single); err != nil {
			return err
		}
		*t = []string{single}
		return nil
	}
	if trimmed[0] == '[' {
		var list []string
		if err := json.Unmarshal(trimmed, &list); err != nil {
			return err
		}
		*t = list
		return nil
	}
	return fmt.Errorf("unsupported schema type token: %s", string(trimmed))
}

type additionalPropsRule struct {
	set    bool
	allow  bool
	schema *schemaNode
}

func (a *additionalPropsRule) UnmarshalJSON(data []byte) error {
	trimmed := bytes.TrimSpace(data)
	a.set = true
	if bytes.Equal(trimmed, []byte("true")) {
		a.allow = true
		return nil
	}
	if bytes.Equal(trimmed, []byte("false")) {
		a.allow = false
		return nil
	}
	if len(trimmed) > 0 && trimmed[0] == '{' {
		var node schemaNode
		dec := json.NewDecoder(bytes.NewReader(trimmed))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&node); err != nil {
			return err
		}
		a.allow = true
		a.schema = &node
		return nil
	}
	return fmt.Errorf("unsupported additionalProperties token: %s", string(trimmed))
}

type schemaNode struct {
	Schema               string                 `json:"$schema,omitempty"`
	ID                   string                 `json:"$id,omitempty"`
	Title                string                 `json:"title,omitempty"`
	Description          string                 `json:"description,omitempty"`
	Defs                 map[string]*schemaNode `json:"$defs,omitempty"`
	Ref                  string                 `json:"$ref,omitempty"`
	OneOf                []*schemaNode          `json:"oneOf,omitempty"`
	Type                 schemaTypeList         `json:"type,omitempty"`
	Const                json.RawMessage        `json:"const,omitempty"`
	Enum                 []json.RawMessage      `json:"enum,omitempty"`
	Required             []string               `json:"required,omitempty"`
	Properties           map[string]*schemaNode `json:"properties,omitempty"`
	AdditionalProperties additionalPropsRule    `json:"additionalProperties,omitempty"`
	MinProperties        *int                   `json:"minProperties,omitempty"`
	Items                *schemaNode            `json:"items,omitempty"`
	MinItems             *int                   `json:"minItems,omitempty"`
	MaxItems             *int                   `json:"maxItems,omitempty"`
	UniqueItems          bool                   `json:"uniqueItems,omitempty"`
	MinLength            *int                   `json:"minLength,omitempty"`
	Pattern              string                 `json:"pattern,omitempty"`
	Minimum              *float64               `json:"minimum,omitempty"`
	Maximum              *float64               `json:"maximum,omitempty"`
	ExclusiveMinimum     *float64               `json:"exclusiveMinimum,omitempty"`

	compiledPattern *regexp.Regexp
}

func compileSchemaPatterns(node *schemaNode) error {
	if node == nil {
		return nil
	}
	if node.Pattern != "" {
		re, err := regexp.Compile(node.Pattern)
		if err != nil {
			return fmt.Errorf("compile schema pattern %q: %w", node.Pattern, err)
		}
		node.compiledPattern = re
	}
	for _, def := range node.Defs {
		if err := compileSchemaPatterns(def); err != nil {
			return err
		}
	}
	for _, sub := range node.OneOf {
		if err := compileSchemaPatterns(sub); err != nil {
			return err
		}
	}
	for _, prop := range node.Properties {
		if err := compileSchemaPatterns(prop); err != nil {
			return err
		}
	}
	if node.AdditionalProperties.schema != nil {
		if err := compileSchemaPatterns(node.AdditionalProperties.schema); err != nil {
			return err
		}
	}
	if node.Items != nil {
		if err := compileSchemaPatterns(node.Items); err != nil {
			return err
		}
	}
	return nil
}

var (
	bundledSchemaOnce sync.Once
	bundledSchemaRoot *schemaNode
	bundledSchemaErr  error
)

func loadBundledSchema() (*schemaNode, error) {
	bundledSchemaOnce.Do(func() {
		var root schemaNode
		dec := json.NewDecoder(bytes.NewReader(embeddedPolicySchemaJSON))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&root); err != nil {
			bundledSchemaErr = fmt.Errorf("decode bundled policy schema: %w", err)
			return
		}
		if err := dec.Decode(&struct{}{}); err != io.EOF {
			bundledSchemaErr = fmt.Errorf("bundled policy schema has trailing tokens")
			return
		}
		if err := compileSchemaPatterns(&root); err != nil {
			bundledSchemaErr = err
			return
		}
		bundledSchemaRoot = &root
	})
	return bundledSchemaRoot, bundledSchemaErr
}

// ValidateDocumentAgainstBundledSchema validates raw JSON bytes against the
// embedded offline v1 policy schema and checks the document kind and schema_version.
func validateDocumentAgainstBundledSchema(data []byte, relPath, expectedKind string) error {
	root, err := loadBundledSchema()
	if err != nil {
		return err
	}
	trimmed := bytes.TrimSpace(data)
	if len(trimmed) == 0 {
		return fmt.Errorf("%s: empty policy document", relPath)
	}
	if err := validateJSONSyntaxAndNoDupKeys(trimmed); err != nil {
		return fmt.Errorf("%s: %w", relPath, err)
	}
	if err := validateNode(root, root, trimmed, "$"); err != nil {
		return fmt.Errorf("%s: %w", relPath, err)
	}
	fields, err := parseStrictObject(trimmed)
	if err != nil {
		return fmt.Errorf("%s: %w", relPath, err)
	}
	var version int
	if err := json.Unmarshal(fields["schema_version"], &version); err != nil || version != 1 {
		return fmt.Errorf("%s: unsupported schema_version %s", relPath, string(fields["schema_version"]))
	}
	var kind string
	if err := json.Unmarshal(fields["kind"], &kind); err != nil || kind != expectedKind {
		return fmt.Errorf("%s: expected kind %q, got %q", relPath, expectedKind, kind)
	}
	return nil
}

func validateJSONSyntaxAndNoDupKeys(data []byte) error {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	if err := walkNoDupKeys(dec); err != nil {
		return err
	}
	if _, err := dec.Token(); err != io.EOF {
		return fmt.Errorf("unexpected trailing JSON tokens")
	}
	return nil
}

func walkNoDupKeys(dec *json.Decoder) error {
	tok, err := dec.Token()
	if err != nil {
		return err
	}
	delim, ok := tok.(json.Delim)
	if !ok {
		return nil
	}
	switch delim {
	case '{':
		seen := make(map[string]struct{})
		for dec.More() {
			keyTok, err := dec.Token()
			if err != nil {
				return err
			}
			key, ok := keyTok.(string)
			if !ok {
				return fmt.Errorf("expected object key string")
			}
			if _, dup := seen[key]; dup {
				return fmt.Errorf("duplicate JSON key %q", key)
			}
			seen[key] = struct{}{}
			if err := walkNoDupKeys(dec); err != nil {
				return err
			}
		}
		endTok, err := dec.Token()
		if err != nil {
			return err
		}
		if endTok != json.Delim('}') {
			return fmt.Errorf("expected closing '}'")
		}
	case '[':
		for dec.More() {
			if err := walkNoDupKeys(dec); err != nil {
				return err
			}
		}
		endTok, err := dec.Token()
		if err != nil {
			return err
		}
		if endTok != json.Delim(']') {
			return fmt.Errorf("expected closing ']'")
		}
	}
	return nil
}

func parseStrictObject(raw []byte) (map[string]json.RawMessage, error) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		return nil, fmt.Errorf("expected JSON object")
	}
	var obj map[string]json.RawMessage
	if err := json.Unmarshal(trimmed, &obj); err != nil {
		return nil, err
	}
	return obj, nil
}

func parseStrictArray(raw []byte) ([]json.RawMessage, error) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '[' {
		return nil, fmt.Errorf("expected JSON array")
	}
	var arr []json.RawMessage
	if err := json.Unmarshal(trimmed, &arr); err != nil {
		return nil, err
	}
	return arr, nil
}

func jsonValueKind(raw []byte) (string, error) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return "", fmt.Errorf("empty JSON value")
	}
	switch trimmed[0] {
	case '{':
		return "object", nil
	case '[':
		return "array", nil
	case '"':
		return "string", nil
	case 't', 'f':
		return "boolean", nil
	case 'n':
		return "null", nil
	case '-', '0', '1', '2', '3', '4', '5', '6', '7', '8', '9':
		numStr := string(trimmed)
		if _, err := strconv.ParseInt(numStr, 10, 64); err == nil {
			return "integer", nil
		}
		f, err := strconv.ParseFloat(numStr, 64)
		if err != nil || math.IsNaN(f) || math.IsInf(f, 0) {
			return "", fmt.Errorf("invalid JSON number %q", numStr)
		}
		return "number", nil
	default:
		return "", fmt.Errorf("unexpected JSON token %q", string(trimmed))
	}
}

func matchesType(raw []byte, allowed []string) (bool, string, error) {
	kind, err := jsonValueKind(raw)
	if err != nil {
		return false, "", err
	}
	for _, want := range allowed {
		if want == kind {
			return true, kind, nil
		}
		if want == "number" && kind == "integer" {
			return true, kind, nil
		}
	}
	return false, kind, nil
}

func jsonScalarEqual(a, b []byte) (bool, error) {
	kindA, err := jsonValueKind(a)
	if err != nil {
		return false, err
	}
	kindB, err := jsonValueKind(b)
	if err != nil {
		return false, err
	}
	isNumA := kindA == "integer" || kindA == "number"
	isNumB := kindB == "integer" || kindB == "number"
	if isNumA && isNumB {
		fa, err := strconv.ParseFloat(string(bytes.TrimSpace(a)), 64)
		if err != nil {
			return false, err
		}
		fb, err := strconv.ParseFloat(string(bytes.TrimSpace(b)), 64)
		if err != nil {
			return false, err
		}
		return fa == fb, nil
	}
	if kindA != kindB {
		return false, nil
	}
	switch kindA {
	case "string":
		var sa, sb string
		if err := json.Unmarshal(a, &sa); err != nil {
			return false, err
		}
		if err := json.Unmarshal(b, &sb); err != nil {
			return false, err
		}
		return sa == sb, nil
	case "boolean":
		var ba, bb bool
		if err := json.Unmarshal(a, &ba); err != nil {
			return false, err
		}
		if err := json.Unmarshal(b, &bb); err != nil {
			return false, err
		}
		return ba == bb, nil
	case "null":
		return true, nil
	default:
		ca, err := canonicalizeRawJSON(a)
		if err != nil {
			return false, err
		}
		cb, err := canonicalizeRawJSON(b)
		if err != nil {
			return false, err
		}
		return ca == cb, nil
	}
}

func canonicalizeRawJSON(raw []byte) (string, error) {
	kind, err := jsonValueKind(raw)
	if err != nil {
		return "", err
	}
	switch kind {
	case "string":
		var s string
		if err := json.Unmarshal(raw, &s); err != nil {
			return "", err
		}
		var buf bytes.Buffer
		enc := json.NewEncoder(&buf)
		enc.SetEscapeHTML(false)
		if err := enc.Encode(s); err != nil {
			return "", err
		}
		return strings.TrimSuffix(buf.String(), "\n"), nil
	case "boolean", "null":
		return string(bytes.TrimSpace(raw)), nil
	case "integer":
		v, err := strconv.ParseInt(string(bytes.TrimSpace(raw)), 10, 64)
		if err != nil {
			return "", err
		}
		return strconv.FormatInt(v, 10), nil
	case "number":
		f, err := strconv.ParseFloat(string(bytes.TrimSpace(raw)), 64)
		if err != nil {
			return "", err
		}
		if f == 0 {
			f = 0
		}
		b, err := json.Marshal(f)
		if err != nil {
			return "", err
		}
		return string(b), nil
	case "array":
		items, err := parseStrictArray(raw)
		if err != nil {
			return "", err
		}
		parts := make([]string, len(items))
		for i, item := range items {
			c, err := canonicalizeRawJSON(item)
			if err != nil {
				return "", err
			}
			parts[i] = c
		}
		return "[" + strings.Join(parts, ",") + "]", nil
	case "object":
		obj, err := parseStrictObject(raw)
		if err != nil {
			return "", err
		}
		keys := make([]string, 0, len(obj))
		for k := range obj {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		parts := make([]string, 0, len(keys))
		for _, k := range keys {
			kb, err := canonicalizeRawJSON([]byte(strconv.Quote(k)))
			if err != nil {
				return "", err
			}
			vb, err := canonicalizeRawJSON(obj[k])
			if err != nil {
				return "", err
			}
			parts = append(parts, kb+":"+vb)
		}
		return "{" + strings.Join(parts, ",") + "}", nil
	default:
		return "", fmt.Errorf("unsupported JSON kind %q", kind)
	}
}

func resolveRef(root *schemaNode, ref string) (*schemaNode, error) {
	const prefix = "#/$defs/"
	if !strings.HasPrefix(ref, prefix) {
		return nil, fmt.Errorf("unsupported schema $ref %q", ref)
	}
	name := strings.TrimPrefix(ref, prefix)
	target, ok := root.Defs[name]
	if !ok || target == nil {
		return nil, fmt.Errorf("missing schema definition %q", name)
	}
	return target, nil
}

func validateNode(root, node *schemaNode, raw []byte, path string) error {
	if node.Ref != "" {
		target, err := resolveRef(root, node.Ref)
		if err != nil {
			return fmt.Errorf("%s: %w", path, err)
		}
		if err := validateNode(root, target, raw, path); err != nil {
			return err
		}
	}

	kind, err := jsonValueKind(raw)
	if err != nil {
		return fmt.Errorf("%s: %w", path, err)
	}
	if len(node.Type) > 0 {
		ok, actual, err := matchesType(raw, node.Type)
		if err != nil {
			return fmt.Errorf("%s: %w", path, err)
		}
		if !ok {
			return fmt.Errorf("%s: expected type %v, got %s", path, []string(node.Type), actual)
		}
	}

	if len(node.Const) > 0 {
		eq, err := jsonScalarEqual(raw, node.Const)
		if err != nil {
			return fmt.Errorf("%s: %w", path, err)
		}
		if !eq {
			return fmt.Errorf("%s: expected const %s, got %s", path, string(node.Const), string(bytes.TrimSpace(raw)))
		}
	}

	if len(node.Enum) > 0 {
		matched := false
		for _, candidate := range node.Enum {
			eq, err := jsonScalarEqual(raw, candidate)
			if err != nil {
				return fmt.Errorf("%s: %w", path, err)
			}
			if eq {
				matched = true
				break
			}
		}
		if !matched {
			return fmt.Errorf("%s: value %s is not in allowed enum", path, string(bytes.TrimSpace(raw)))
		}
	}

	switch kind {
	case "string":
		var str string
		if err := json.Unmarshal(raw, &str); err != nil {
			return fmt.Errorf("%s: invalid string: %w", path, err)
		}
		if node.MinLength != nil && utf8.RuneCountInString(str) < *node.MinLength {
			return fmt.Errorf("%s: string length %d is below minimum %d", path, utf8.RuneCountInString(str), *node.MinLength)
		}
		if node.compiledPattern != nil && !node.compiledPattern.MatchString(str) {
			return fmt.Errorf("%s: string %q does not match pattern %q", path, str, node.Pattern)
		}
	case "integer", "number":
		f, err := strconv.ParseFloat(string(bytes.TrimSpace(raw)), 64)
		if err != nil || math.IsNaN(f) || math.IsInf(f, 0) {
			return fmt.Errorf("%s: invalid number %s", path, string(bytes.TrimSpace(raw)))
		}
		if node.Minimum != nil && f < *node.Minimum {
			return fmt.Errorf("%s: value %v is below minimum %v", path, f, *node.Minimum)
		}
		if node.Maximum != nil && f > *node.Maximum {
			return fmt.Errorf("%s: value %v exceeds maximum %v", path, f, *node.Maximum)
		}
		if node.ExclusiveMinimum != nil && f <= *node.ExclusiveMinimum {
			return fmt.Errorf("%s: value %v must be > %v", path, f, *node.ExclusiveMinimum)
		}
	case "array":
		items, err := parseStrictArray(raw)
		if err != nil {
			return fmt.Errorf("%s: %w", path, err)
		}
		if node.MinItems != nil && len(items) < *node.MinItems {
			return fmt.Errorf("%s: array length %d is below minItems %d", path, len(items), *node.MinItems)
		}
		if node.MaxItems != nil && len(items) > *node.MaxItems {
			return fmt.Errorf("%s: array length %d exceeds maxItems %d", path, len(items), *node.MaxItems)
		}
		if node.UniqueItems {
			seen := make(map[string]struct{}, len(items))
			for idx, item := range items {
				canon, err := canonicalizeRawJSON(item)
				if err != nil {
					return fmt.Errorf("%s[%d]: %w", path, idx, err)
				}
				if _, dup := seen[canon]; dup {
					return fmt.Errorf("%s[%d]: duplicate array item %s", path, idx, canon)
				}
				seen[canon] = struct{}{}
			}
		}
		if node.Items != nil {
			for idx, item := range items {
				if err := validateNode(root, node.Items, item, fmt.Sprintf("%s[%d]", path, idx)); err != nil {
					return err
				}
			}
		}
	case "object":
		obj, err := parseStrictObject(raw)
		if err != nil {
			return fmt.Errorf("%s: %w", path, err)
		}
		if node.MinProperties != nil && len(obj) < *node.MinProperties {
			return fmt.Errorf("%s: object has %d properties, below minProperties %d", path, len(obj), *node.MinProperties)
		}
		for _, req := range node.Required {
			if _, ok := obj[req]; !ok {
				return fmt.Errorf("%s: missing required property %q", path, req)
			}
		}
		keys := make([]string, 0, len(obj))
		for k := range obj {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, k := range keys {
			val := obj[k]
			propPath := path + "." + k
			if propSchema, ok := node.Properties[k]; ok {
				if err := validateNode(root, propSchema, val, propPath); err != nil {
					return err
				}
				continue
			}
			if node.AdditionalProperties.set {
				if !node.AdditionalProperties.allow {
					return fmt.Errorf("%s: unknown property %q", path, k)
				}
				if node.AdditionalProperties.schema != nil {
					if err := validateNode(root, node.AdditionalProperties.schema, val, propPath); err != nil {
						return err
					}
				}
			}
		}
	}

	if len(node.OneOf) > 0 {
		matches := 0
		var firstErr error
		var matchedKindErr error
		var docKind json.RawMessage
		if kind == "object" {
			if obj, objErr := parseStrictObject(raw); objErr == nil {
				docKind = obj["kind"]
			}
		}
		for _, branch := range node.OneOf {
			err := validateNode(root, branch, raw, path)
			if err == nil {
				matches++
				continue
			}
			if firstErr == nil {
				firstErr = err
			}
			if len(docKind) > 0 && matchedKindErr == nil {
				target := branch
				if target.Ref != "" {
					if resolved, refErr := resolveRef(root, target.Ref); refErr == nil {
						target = resolved
					}
				}
				if kindProp := target.Properties["kind"]; kindProp != nil && len(kindProp.Const) > 0 {
					if eq, eqErr := jsonScalarEqual(docKind, kindProp.Const); eqErr == nil && eq {
						matchedKindErr = err
					}
				}
			}
		}
		if matches != 1 {
			if matches == 0 {
				if matchedKindErr != nil {
					return fmt.Errorf("%s: %w", path, matchedKindErr)
				}
				if firstErr != nil {
					return fmt.Errorf("%s: document did not match any v1 policy schema branch: %w", path, firstErr)
				}
			}
			return fmt.Errorf("%s: document matched %d oneOf branches (expected 1)", path, matches)
		}
	}

	return nil
}
