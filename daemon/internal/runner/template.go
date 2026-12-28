package runner

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/url"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
)

const (
	// ResultDocumentFormatV1 is the supported WGS Extract CLI result document schema.
	ResultDocumentFormatV1 = "wgsextract.result/1"
	// ResultDocumentPathPlaceholder stands in resultDocument.arguments for the temp JSON file.
	ResultDocumentPathPlaceholder = "{{resultDocumentPath}}"
)

var (
	placeholderPattern       = regexp.MustCompile(`\{\{([^}]+)\}\}`)
	singlePlaceholderPattern = regexp.MustCompile(`^\{\{([^}]+)\}\}$`)
	safeShellTokenPattern    = regexp.MustCompile(`^[A-Za-z0-9_./-]+$`)
	selectedFieldPattern     = regexp.MustCompile(`^[\w-]+$`)
	negativeNumberPattern    = regexp.MustCompile(`^-\d+(?:\.\d+)?$`)

	// ErrUnsafeExecutable indicates a manifest command executable uses disallowed placeholders or escapes the bundle.
	ErrUnsafeExecutable = errors.New("unsafe command executable")
	// ErrUnsafeArgument indicates a client-supplied value attempted option or NUL injection.
	ErrUnsafeArgument = errors.New("unsafe command argument")

	allowedExecutablePlaceholders = map[string]struct{}{
		"bundleRoot":      {},
		"bundleWorkspace": {},
		"usersWorkspace":  {},
		"home":            {},
		"hostPlatform":    {},
	}
)

// CommandSpec defines a Classic manifest command with required and optional argument groups.
type CommandSpec struct {
	Executable        string     `json:"executable"`
	Arguments         []string   `json:"arguments,omitempty"`
	OptionalArguments [][]string `json:"optionalArguments,omitempty"`
}

// LastResultDocumentPaths holds the saved last/last-failed result document paths.
type LastResultDocumentPaths struct {
	Last       string `json:"last,omitempty"`
	LastFailed string `json:"lastFailed,omitempty"`
}

// CommandContext holds all placeholder sources used to render Classic commands and data sources.
type CommandContext struct {
	SetupReady              bool                     `json:"setupReady,omitempty"`
	UIMode                  string                   `json:"uiMode,omitempty"`
	FieldValues             map[string]any           `json:"fieldValues,omitempty"`
	CheckedOptions          map[string]string        `json:"checkedOptions,omitempty"`
	ConfigValues            map[string]any           `json:"configValues,omitempty"`
	RowValues               map[string]any           `json:"rowValues,omitempty"`
	FileStateValues         map[string]string        `json:"fileStateValues,omitempty"`
	BundleRootPath          string                   `json:"bundleRootPath,omitempty"`
	UsersWorkspacePath      string                   `json:"usersWorkspacePath,omitempty"`
	HomePath                string                   `json:"homePath,omitempty"`
	LastResultDocumentPaths *LastResultDocumentPaths `json:"lastResultDocumentPaths,omitempty"`
	MultiPathControls       []string                 `json:"multiPathControls,omitempty"`
}

// ResultDocumentSpec mirrors manifest.resultDocument.
type ResultDocumentSpec struct {
	Format        string   `json:"format"`
	Executables   []string `json:"executables"`
	Arguments     []string `json:"arguments,omitempty"`
	CardArguments []string `json:"cardArguments,omitempty"`
}

// ResultFile represents an entry in a wgsextract.result/1 document's outputs list.
type ResultFile struct {
	Path        string         `json:"path"`
	Role        string         `json:"role"`
	Kind        string         `json:"kind"`
	Exists      bool           `json:"exists"`
	SizeBytes   *int64         `json:"sizeBytes"`
	Fingerprint *string        `json:"fingerprint"`
	Metrics     map[string]any `json:"metrics"`
}

// ResultWarning represents a warning in a wgsextract.result/1 document.
type ResultWarning struct {
	Code    string         `json:"code"`
	Message string         `json:"message"`
	Details map[string]any `json:"details"`
	DocURL  string         `json:"docUrl,omitempty"`
}

// ResultError represents an error block in a wgsextract.result/1 document.
type ResultError struct {
	Kind    string `json:"kind"`
	Message string `json:"message"`
	Code    string `json:"code,omitempty"`
	DocURL  string `json:"docUrl,omitempty"`
}

// ResultDocument is the parsed wgsextract.result/1 document returned in ActionRunResult.
type ResultDocument struct {
	Format       string          `json:"format"`
	Command      string          `json:"command"`
	Status       string          `json:"status"`
	ExitCode     *int            `json:"exitCode"`
	Error        *ResultError    `json:"error"`
	Outputs      []ResultFile    `json:"outputs"`
	Metrics      map[string]any  `json:"metrics"`
	Warnings     []ResultWarning `json:"warnings"`
	ManifestPath *string         `json:"manifestPath"`
	Raw          map[string]any  `json:"raw"`
}

// Paths returns all output paths and the manifest path authorized by this result document.
func (d *ResultDocument) Paths() []string {
	if d == nil {
		return nil
	}
	out := make([]string, 0, len(d.Outputs)+1)
	for _, f := range d.Outputs {
		if f.Path != "" {
			out = append(out, f.Path)
		}
	}
	if d.ManifestPath != nil && *d.ManifestPath != "" {
		out = append(out, *d.ManifestPath)
	}
	return out
}

// SplitPathList splits a newline-delimited string or string slice into non-empty trimmed paths.
func SplitPathList(v any) []string {
	if v == nil {
		return nil
	}
	switch x := v.(type) {
	case []string:
		out := make([]string, 0, len(x))
		for _, item := range x {
			if t := strings.TrimSpace(item); t != "" {
				out = append(out, t)
			}
		}
		return out
	case []any:
		out := make([]string, 0, len(x))
		for _, item := range x {
			if t := strings.TrimSpace(scalarString(item)); t != "" {
				out = append(out, t)
			}
		}
		return out
	default:
		s := scalarString(v)
		if s == "" {
			return nil
		}
		lines := strings.Split(strings.ReplaceAll(s, "\r\n", "\n"), "\n")
		out := make([]string, 0, len(lines))
		for _, line := range lines {
			if t := strings.TrimSpace(line); t != "" {
				out = append(out, t)
			}
		}
		return out
	}
}

// FirstPathValue returns the first non-empty path from v.
func FirstPathValue(v any) string {
	paths := SplitPathList(v)
	if len(paths) == 0 {
		return ""
	}
	return paths[0]
}

func scalarString(v any) string {
	if v == nil {
		return ""
	}
	switch x := v.(type) {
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

func contextPathList(ctx CommandContext, placeholder string) ([]string, bool) {
	if strings.HasSuffix(placeholder, ".all") {
		base := strings.TrimSuffix(placeholder, ".all")
		raw := rawContextValue(ctx, base)
		return SplitPathList(raw), true
	}
	if strings.HasSuffix(placeholder, ".extra") {
		base := strings.TrimSuffix(placeholder, ".extra")
		raw := rawContextValue(ctx, base)
		all := SplitPathList(raw)
		if len(all) <= 1 {
			return nil, true
		}
		return all[1:], true
	}
	return nil, false
}

func rawContextValue(ctx CommandContext, placeholder string) any {
	if strings.HasPrefix(placeholder, "row.") {
		return ctx.RowValues[strings.TrimPrefix(placeholder, "row.")]
	}
	if strings.HasPrefix(placeholder, "config.") {
		return ctx.ConfigValues[strings.TrimPrefix(placeholder, "config.")]
	}
	if v, ok := ctx.RowValues[placeholder]; ok && v != nil {
		return v
	}
	if v, ok := ctx.CheckedOptions[placeholder]; ok {
		return v
	}
	if v, ok := ctx.FieldValues[placeholder]; ok && v != nil {
		return v
	}
	if v, ok := ctx.ConfigValues[placeholder]; ok && v != nil {
		return v
	}
	return nil
}

func selectedPathField(ctx CommandContext, selector string) string {
	field := scalarString(ctx.FieldValues[selector])
	if selectedFieldPattern.MatchString(field) {
		return field
	}
	return ""
}

func isMultiPathControl(ctx CommandContext, placeholder string) bool {
	for _, id := range ctx.MultiPathControls {
		if id == placeholder {
			return true
		}
	}
	return false
}

// ContextValue resolves a single placeholder token against ctx, matching rendering-context.ts.
func ContextValue(ctx CommandContext, placeholder string) string {
	if strings.HasPrefix(placeholder, "selectedPath.") {
		parts := strings.Split(placeholder, ".")
		if len(parts) < 2 {
			return ""
		}
		field := selectedPathField(ctx, parts[1])
		if field == "" {
			return ""
		}
		if len(parts) == 2 {
			return ContextValue(ctx, field)
		}
		if len(parts) == 3 && (parts[2] == "pathExtension" || parts[2] == "microarrayMissingY" || parts[2] == "microarrayMissingMt") {
			return ctx.FileStateValues[field+"."+parts[2]]
		}
		if len(parts) == 5 && parts[2] == "for" && field == parts[3] && parts[4] != "" {
			return scalarString(rawContextValue(ctx, parts[4]))
		}
		return ""
	}
	switch placeholder {
	case "setupReady":
		if ctx.SetupReady {
			return "true"
		}
		return "false"
	case "uiMode":
		if ctx.UIMode == "advanced" {
			return "advanced"
		}
		return "basic"
	case "bundleRoot", "bundleWorkspace":
		return ctx.BundleRootPath
	case "usersWorkspace":
		if ctx.UsersWorkspacePath != "" {
			return ctx.UsersWorkspacePath
		}
		return ctx.BundleRootPath
	case "home":
		return ctx.HomePath
	case "hostPlatform":
		return CurrentSetupPlatform()
	case "lastResultDocumentPath":
		if ctx.LastResultDocumentPaths != nil {
			return ctx.LastResultDocumentPaths.Last
		}
		return ""
	case "lastFailedResultDocumentPath":
		if ctx.LastResultDocumentPaths != nil {
			return ctx.LastResultDocumentPaths.LastFailed
		}
		return ""
	}
	if v, ok := ctx.FileStateValues[placeholder]; ok {
		return v
	}
	raw := rawContextValue(ctx, placeholder)
	if isMultiPathControl(ctx, placeholder) {
		return FirstPathValue(raw)
	}
	return scalarString(raw)
}

// Interpolate replaces all {{placeholder}} tokens in value using ctx.
func Interpolate(value string, ctx CommandContext) string {
	return placeholderPattern.ReplaceAllStringFunc(value, func(match string) string {
		inner := strings.TrimSpace(match[2 : len(match)-2])
		return ContextValue(ctx, inner)
	})
}

// PlaceholdersIn returns all unique placeholder names referenced across values in order.
func PlaceholdersIn(values []string) []string {
	seen := make(map[string]struct{})
	var out []string
	for _, v := range values {
		for _, m := range placeholderPattern.FindAllStringSubmatch(v, -1) {
			if len(m) < 2 {
				continue
			}
			p := strings.TrimSpace(m[1])
			if p == "" {
				continue
			}
			if _, dup := seen[p]; !dup {
				seen[p] = struct{}{}
				out = append(out, p)
			}
		}
	}
	return out
}

// MissingPlaceholders returns placeholder names in cmd's required executable/arguments that resolve empty.
func MissingPlaceholders(cmd CommandSpec, ctx CommandContext) []string {
	all := make([]string, 0, 1+len(cmd.Arguments))
	all = append(all, cmd.Executable)
	all = append(all, cmd.Arguments...)
	var missing []string
	for _, p := range PlaceholdersIn(all) {
		if strings.TrimSpace(ContextValue(ctx, p)) == "" {
			if strings.HasPrefix(p, "selectedPath.") {
				if field := selectedPathField(ctx, strings.TrimPrefix(p, "selectedPath.")); field != "" {
					missing = append(missing, field)
					continue
				}
			}
			missing = append(missing, p)
		}
	}
	return missing
}

func expandOptionalGroup(group []string, ctx CommandContext) []string {
	placeholders := PlaceholdersIn(group)
	var listPlaceholders []string
	for _, p := range placeholders {
		if _, ok := contextPathList(ctx, p); ok {
			listPlaceholders = append(listPlaceholders, p)
		}
	}
	if len(listPlaceholders) == 1 {
		lp := listPlaceholders[0]
		items, _ := contextPathList(ctx, lp)
		if len(items) == 0 {
			return nil
		}
		for _, p := range placeholders {
			if p != lp && strings.TrimSpace(ContextValue(ctx, p)) == "" {
				return nil
			}
		}
		out := make([]string, 0, len(items)*len(group))
		for _, item := range items {
			for _, arg := range group {
				rendered := placeholderPattern.ReplaceAllStringFunc(arg, func(match string) string {
					p := strings.TrimSpace(match[2 : len(match)-2])
					if p == lp {
						return item
					}
					return ContextValue(ctx, p)
				})
				out = append(out, rendered)
			}
		}
		return out
	}

	for _, p := range placeholders {
		if strings.TrimSpace(ContextValue(ctx, p)) == "" {
			return nil
		}
	}
	out := make([]string, len(group))
	for i, arg := range group {
		out[i] = Interpolate(arg, ctx)
	}
	return out
}

// serverOnlyContext strips all client-supplied maps so executable interpolation can
// never pull values from fieldValues, rowValues, configValues, or checkedOptions.
func serverOnlyContext(ctx CommandContext) CommandContext {
	return CommandContext{
		SetupReady:              ctx.SetupReady,
		UIMode:                  ctx.UIMode,
		BundleRootPath:          ctx.BundleRootPath,
		UsersWorkspacePath:      ctx.UsersWorkspacePath,
		HomePath:                ctx.HomePath,
		LastResultDocumentPaths: ctx.LastResultDocumentPaths,
	}
}

// ValidateCommandExecutable ensures executable contains no NUL bytes and interpolates
// only server-owned placeholders (bundleRoot, bundleWorkspace, usersWorkspace, home, hostPlatform).
func ValidateCommandExecutable(executable string) error {
	trimmed := strings.TrimSpace(executable)
	if trimmed == "" {
		return fmt.Errorf("%w: empty executable", ErrUnsafeExecutable)
	}
	if strings.ContainsRune(trimmed, 0) {
		return fmt.Errorf("%w: NUL byte in executable", ErrUnsafeExecutable)
	}
	for _, p := range PlaceholdersIn([]string{trimmed}) {
		if _, ok := allowedExecutablePlaceholders[p]; !ok {
			return fmt.Errorf("%w: executable placeholder %q is not server-owned", ErrUnsafeExecutable, p)
		}
	}
	return nil
}

// ResolveConfinedExecutable validates the executable template and confines bundle-relative
// or {{bundleRoot}}/{{bundleWorkspace}}-rooted executables strictly inside bundleRoot.
func ResolveConfinedExecutable(templateExecutable, renderedExecutable, bundleRoot string) (string, error) {
	if err := ValidateCommandExecutable(templateExecutable); err != nil {
		return "", err
	}
	if strings.ContainsRune(renderedExecutable, 0) || strings.TrimSpace(renderedExecutable) == "" {
		return "", fmt.Errorf("%w: empty or invalid executable", ErrUnsafeExecutable)
	}
	mustConfine := false
	for _, p := range PlaceholdersIn([]string{templateExecutable}) {
		if p == "bundleRoot" || p == "bundleWorkspace" {
			mustConfine = true
			break
		}
	}
	if !mustConfine && !filepath.IsAbs(templateExecutable) && !strings.HasPrefix(templateExecutable, "{{") {
		// Relative path with path separator (e.g. "scripts/run.sh" or "../escape.sh") must stay inside bundleRoot.
		if strings.ContainsAny(templateExecutable, `/\`) || IsPlatformScriptReference(renderedExecutable, bundleRoot) {
			mustConfine = true
		}
	}
	if mustConfine || IsPlatformScriptReference(renderedExecutable, bundleRoot) {
		if bundleRoot == "" {
			return "", fmt.Errorf("%w: bundle root required for bundle executable", ErrUnsafeExecutable)
		}
		resolved, err := ResolvePlatformScriptPath(renderedExecutable, bundleRoot)
		if err != nil {
			return "", fmt.Errorf("%w: %v", ErrUnsafeExecutable, err)
		}
		return resolved, nil
	}
	return renderedExecutable, nil
}

// RenderedCommand interpolates executable (strictly against server-owned context),
// base arguments (expanding .all/.extra path lists), and optional argument groups
// (omitting any group whose placeholder is empty).
func RenderedCommand(cmd CommandSpec, ctx CommandContext) CommandSpec {
	baseArgs := make([]string, 0, len(cmd.Arguments))
	for _, arg := range cmd.Arguments {
		if m := singlePlaceholderPattern.FindStringSubmatch(strings.TrimSpace(arg)); len(m) == 2 {
			if list, ok := contextPathList(ctx, strings.TrimSpace(m[1])); ok {
				baseArgs = append(baseArgs, list...)
				continue
			}
		}
		baseArgs = append(baseArgs, Interpolate(arg, ctx))
	}
	var optArgs []string
	for _, group := range cmd.OptionalArguments {
		optArgs = append(optArgs, expandOptionalGroup(group, ctx)...)
	}
	return CommandSpec{
		Executable: Interpolate(cmd.Executable, serverOnlyContext(ctx)),
		Arguments:  append(baseArgs, optArgs...),
	}
}

type manifestSlotPolicy struct {
	isPathControl   bool
	isOptionControl bool
	allowedOptions  map[string]struct{}
}

func manifestControlPolicies(manifest *BundleManifest) map[string]manifestSlotPolicy {
	if manifest == nil {
		return nil
	}
	policies := make(map[string]manifestSlotPolicy)
	for _, page := range manifest.Pages {
		for _, section := range page.Sections {
			for _, ctrl := range section.Controls {
				p := manifestSlotPolicy{
					isPathControl: ctrl.Kind == "path",
				}
				if len(ctrl.Options) > 0 {
					p.isOptionControl = true
					p.allowedOptions = make(map[string]struct{}, len(ctrl.Options))
					for _, opt := range ctrl.Options {
						if opt.ID != "" {
							p.allowedOptions[opt.ID] = struct{}{}
						}
					}
				}
				if ctrl.ID != "" {
					policies[ctrl.ID] = p
				}
				for _, setting := range ctrl.Settings {
					sp := manifestSlotPolicy{
						isPathControl: setting.Kind == "path",
					}
					if len(setting.Options) > 0 {
						sp.isOptionControl = true
						sp.allowedOptions = make(map[string]struct{}, len(setting.Options))
						for _, opt := range setting.Options {
							if opt.ID != "" {
								sp.allowedOptions[opt.ID] = struct{}{}
							}
						}
					}
					for _, key := range []string{setting.ID, setting.Key} {
						if key != "" {
							policies[key] = sp
						}
					}
				}
			}
		}
	}
	return policies
}

func placeholderBaseID(placeholder string) string {
	base := placeholder
	base = strings.TrimPrefix(base, "row.")
	base = strings.TrimPrefix(base, "config.")
	base = strings.TrimSuffix(base, ".all")
	base = strings.TrimSuffix(base, ".extra")
	return base
}

func isServerOwnedPlaceholder(placeholder string) bool {
	switch placeholder {
	case "setupReady", "uiMode", "bundleRoot", "bundleWorkspace", "usersWorkspace", "home",
		"hostPlatform", "lastResultDocumentPath", "lastFailedResultDocumentPath":
		return true
	default:
		return false
	}
}

// ValidateRenderedArguments checks that client-supplied placeholder values cannot inject
// CLI flags/options or NUL bytes into argv. Intentional option slots declared via manifest
// control options (e.g. checkboxGroup with id "--force") are restricted strictly to their
// manifest-declared option IDs.
func ValidateRenderedArguments(manifest *BundleManifest, cmd CommandSpec, ctx CommandContext) error {
	if err := ValidateCommandExecutable(cmd.Executable); err != nil {
		return err
	}
	policies := manifestControlPolicies(manifest)

	validateTemplateSeq := func(templates []string) error {
		for idx, tpl := range templates {
			if strings.ContainsRune(tpl, 0) {
				return fmt.Errorf("%w: NUL byte in argument template", ErrUnsafeArgument)
			}
			trimmed := strings.TrimSpace(tpl)
			// Only templates whose leading bytes come from a placeholder can inject a leading '-'.
			if !strings.HasPrefix(trimmed, "{{") {
				rendered := Interpolate(tpl, ctx)
				if strings.ContainsRune(rendered, 0) {
					return fmt.Errorf("%w: NUL byte in argument", ErrUnsafeArgument)
				}
				continue
			}

			precededByLiteralFlag := idx > 0 &&
				strings.HasPrefix(strings.TrimSpace(templates[idx-1]), "-") &&
				!strings.Contains(templates[idx-1], "{{")

			if m := singlePlaceholderPattern.FindStringSubmatch(trimmed); len(m) == 2 {
				placeholder := strings.TrimSpace(m[1])
				if isServerOwnedPlaceholder(placeholder) {
					rendered := ContextValue(ctx, placeholder)
					if strings.ContainsRune(rendered, 0) {
						return fmt.Errorf("%w: NUL byte in server placeholder %q", ErrUnsafeArgument, placeholder)
					}
					continue
				}
				if list, isList := contextPathList(ctx, placeholder); isList {
					for _, item := range list {
						if err := validateValueSlot(placeholder, item, true, precededByLiteralFlag, policies, ctx); err != nil {
							return err
						}
					}
					continue
				}
				rendered := ContextValue(ctx, placeholder)
				if err := validateValueSlot(placeholder, rendered, false, precededByLiteralFlag, policies, ctx); err != nil {
					return err
				}
				continue
			}

			// Mixed template starting with a placeholder (e.g. "{{dir}}/file").
			rendered := Interpolate(tpl, ctx)
			if strings.ContainsRune(rendered, 0) {
				return fmt.Errorf("%w: NUL byte in argument", ErrUnsafeArgument)
			}
			if strings.HasPrefix(rendered, "-") {
				return fmt.Errorf("%w: interpolated argument %q starts with '-'", ErrUnsafeArgument, tpl)
			}
		}
		return nil
	}

	if err := validateTemplateSeq(cmd.Arguments); err != nil {
		return err
	}
	for _, group := range cmd.OptionalArguments {
		// Validate active optional groups (skip groups that would be omitted because a placeholder is empty).
		if len(expandOptionalGroup(group, ctx)) == 0 {
			continue
		}
		if err := validateTemplateSeq(group); err != nil {
			return err
		}
	}
	return nil
}

func validateValueSlot(
	placeholder, value string,
	isList bool,
	precededByLiteralFlag bool,
	policies map[string]manifestSlotPolicy,
	ctx CommandContext,
) error {
	if strings.ContainsRune(value, 0) {
		return fmt.Errorf("%w: NUL byte in %q", ErrUnsafeArgument, placeholder)
	}
	if value == "" {
		return nil
	}
	base := placeholderBaseID(placeholder)
	isPathLike := isList || strings.HasPrefix(placeholder, "selectedPath.") || isMultiPathControl(ctx, base)

	if policy, ok := policies[base]; ok {
		if policy.isPathControl {
			isPathLike = true
		}
		if policy.isOptionControl && !isPathLike {
			// Intentional manifest-declared option slot: allow ONLY values declared in manifest options.
			if _, exact := policy.allowedOptions[value]; exact {
				return nil
			}
			// checkboxGroup joins multiple checked option IDs with spaces.
			tokens := strings.Fields(value)
			if len(tokens) > 0 {
				allAllowed := true
				for _, tok := range tokens {
					if _, ok := policy.allowedOptions[tok]; !ok {
						allAllowed = false
						break
					}
				}
				if allAllowed {
					return nil
				}
			}
			if strings.HasPrefix(value, "-") {
				return fmt.Errorf("%w: option %q is not declared by manifest control %q", ErrUnsafeArgument, value, base)
			}
		}
	}

	if !strings.HasPrefix(value, "-") {
		return nil
	}
	if isPathLike {
		return fmt.Errorf("%w: path/list placeholder %q cannot start with '-': %q", ErrUnsafeArgument, placeholder, value)
	}
	if precededByLiteralFlag && negativeNumberPattern.MatchString(value) {
		return nil
	}
	return fmt.Errorf("%w: client value for %q cannot start with '-': %q", ErrUnsafeArgument, placeholder, value)
}

// ShellQuote formats an argument for human-readable command display.
func ShellQuote(v string) string {
	if safeShellTokenPattern.MatchString(v) {
		return v
	}
	return "'" + strings.ReplaceAll(v, "'", `'\''`) + "'"
}

// CommandLine formats an executable and arguments for display.
func CommandLine(executable string, args []string) string {
	parts := make([]string, 0, 1+len(args))
	parts = append(parts, ShellQuote(executable))
	for _, a := range args {
		parts = append(parts, ShellQuote(a))
	}
	return strings.Join(parts, " ")
}

// ResultDocumentInFile reports whether spec asks the command to write its result document to a file.
func ResultDocumentInFile(spec *ResultDocumentSpec) bool {
	if spec == nil {
		return false
	}
	for _, arg := range spec.Arguments {
		if strings.Contains(arg, ResultDocumentPathPlaceholder) {
			return true
		}
	}
	return false
}

// CommandWithResultArguments appends resultDocument arguments (and card arguments when card is true).
func CommandWithResultArguments(cmd CommandSpec, spec *ResultDocumentSpec, documentPath string, card bool) CommandSpec {
	if spec == nil {
		return cmd
	}
	added := make([]string, 0, len(spec.Arguments)+len(spec.CardArguments))
	for _, arg := range spec.Arguments {
		added = append(added, strings.ReplaceAll(arg, ResultDocumentPathPlaceholder, documentPath))
	}
	if card {
		added = append(added, spec.CardArguments...)
	}
	if len(added) == 0 {
		return cmd
	}
	cp := cmd
	cp.OptionalArguments = append(append([][]string(nil), cmd.OptionalArguments...), added)
	return cp
}

// ParseResultDocumentText parses a wgsextract.result/1 JSON string. Returns nil if invalid or schema mismatch.
func ParseResultDocumentText(text, format string) *ResultDocument {
	trimmed := strings.TrimSpace(text)
	if trimmed == "" {
		return nil
	}
	var raw map[string]any
	if err := json.Unmarshal([]byte(trimmed), &raw); err != nil || raw == nil {
		return nil
	}
	doc := ParseResultDocument(raw, format)
	if doc == nil || len(doc.Outputs) == 0 {
		return doc
	}
	// Raw and metrics retain their float64 contract with existing consumers.
	// Decode only output sizes a second time to avoid rounding integer tokens.
	var fields struct {
		Outputs []json.RawMessage `json:"outputs"`
	}
	if err := json.Unmarshal([]byte(trimmed), &fields); err != nil {
		return doc
	}
	outputIndex := 0
	for _, item := range fields.Outputs {
		var output map[string]json.RawMessage
		if err := json.Unmarshal(item, &output); err != nil {
			continue
		}
		var path string
		if err := json.Unmarshal(output["path"], &path); err != nil || path == "" {
			continue
		}
		doc.Outputs[outputIndex].SizeBytes = nil
		var size any
		decoder := json.NewDecoder(strings.NewReader(string(output["size_bytes"])))
		decoder.UseNumber()
		if err := decoder.Decode(&size); err == nil {
			if n, ok := exactSize(size); ok {
				doc.Outputs[outputIndex].SizeBytes = &n
			}
		}
		outputIndex++
	}
	return doc
}

// ParseResultDocument validates and normalizes a raw result document object.
func ParseResultDocument(raw map[string]any, format string) *ResultDocument {
	if raw == nil {
		return nil
	}
	if format == "" {
		format = ResultDocumentFormatV1
	}
	schema, _ := raw["schema"].(string)
	status, ok := raw["status"].(string)
	if schema != format || !ok {
		return nil
	}
	doc := &ResultDocument{
		Format:   format,
		Command:  stringField(raw["command"]),
		Status:   status,
		Outputs:  make([]ResultFile, 0),
		Metrics:  extractScalars(raw["metrics"]),
		Warnings: make([]ResultWarning, 0),
		Raw:      raw,
	}
	if code, ok := floatField(raw["exit_code"]); ok {
		c := int(code)
		doc.ExitCode = &c
	}
	if errMap, ok := raw["error"].(map[string]any); ok && errMap != nil {
		re := &ResultError{
			Kind:    stringField(errMap["kind"]),
			Message: stringField(errMap["message"]),
			Code:    stringField(errMap["code"]),
			DocURL:  sanitizeDocURL(errMap["doc_url"]),
		}
		doc.Error = re
	}
	if outputs, ok := raw["outputs"].([]any); ok {
		for _, item := range outputs {
			m, ok := item.(map[string]any)
			if !ok || m == nil {
				continue
			}
			p := stringField(m["path"])
			if p == "" {
				continue
			}
			exists := true
			if b, ok := m["exists"].(bool); ok {
				exists = b
			}
			rf := ResultFile{
				Path:    p,
				Role:    stringField(m["role"]),
				Kind:    stringField(m["kind"]),
				Exists:  exists,
				Metrics: extractScalars(m["metrics"]),
			}
			if n, ok := exactSize(m["size_bytes"]); ok {
				rf.SizeBytes = &n
			}
			if fp := stringField(m["fingerprint"]); fp != "" {
				rf.Fingerprint = &fp
			}
			doc.Outputs = append(doc.Outputs, rf)
		}
	}
	if warnings, ok := raw["warnings"].([]any); ok {
		for _, item := range warnings {
			m, ok := item.(map[string]any)
			if !ok || m == nil {
				continue
			}
			code := stringField(m["code"])
			if code == "" {
				code = "warning"
			}
			doc.Warnings = append(doc.Warnings, ResultWarning{
				Code:    code,
				Message: stringField(m["message"]),
				Details: extractScalars(m["details"]),
				DocURL:  sanitizeDocURL(m["doc_url"]),
			})
		}
	}
	if mp := stringField(raw["manifest"]); mp != "" {
		doc.ManifestPath = &mp
	}
	return doc
}

func stringField(v any) string {
	s, _ := v.(string)
	return s
}

func exactSize(v any) (int64, bool) {
	switch n := v.(type) {
	case json.Number:
		value, err := n.Int64()
		return value, err == nil && value >= 0
	case int64:
		return n, n >= 0
	case int:
		return int64(n), n >= 0
	case float64:
		return int64(n), n >= 0 && n < float64(math.MaxInt64) && math.Trunc(n) == n
	default:
		return 0, false
	}
}

func floatField(v any) (float64, bool) {
	switch x := v.(type) {
	case float64:
		return x, true
	case int:
		return float64(x), true
	case int64:
		return float64(x), true
	case json.Number:
		f, err := x.Float64()
		return f, err == nil
	default:
		return 0, false
	}
}

func extractScalars(v any) map[string]any {
	out := make(map[string]any)
	m, ok := v.(map[string]any)
	if !ok || m == nil {
		return out
	}
	for k, item := range m {
		switch item.(type) {
		case nil, string, bool, float64, int, int64, json.Number:
			out[k] = item
		}
	}
	return out
}

func sanitizeDocURL(v any) string {
	s, ok := v.(string)
	if !ok || s == "" {
		return ""
	}
	u, err := url.Parse(strings.TrimSpace(s))
	if err != nil {
		return ""
	}
	if u.Scheme != "https" && u.Scheme != "http" {
		return ""
	}
	if u.Host == "" {
		return ""
	}
	return u.String()
}

// EvaluateNumeric evaluates simple arithmetic expressions used by manifest prechecks
// (numbers, +, -, *, /, parentheses, spaces), matching rendering.ts's evaluateNumeric.
func EvaluateNumeric(expr string) float64 {
	p := &numParser{src: expr}
	val, ok := p.parseExpr()
	p.skipSpaces()
	if !ok || p.pos != len(p.src) || math.IsNaN(val) || math.IsInf(val, 0) {
		return math.NaN()
	}
	return val
}

type numParser struct {
	src string
	pos int
}

func (p *numParser) skipSpaces() {
	for p.pos < len(p.src) && (p.src[p.pos] == ' ' || p.src[p.pos] == '\t' || p.src[p.pos] == '\n' || p.src[p.pos] == '\r') {
		p.pos++
	}
}

func (p *numParser) parseExpr() (float64, bool) {
	left, ok := p.parseTerm()
	if !ok {
		return 0, false
	}
	for {
		p.skipSpaces()
		if p.pos >= len(p.src) {
			return left, true
		}
		op := p.src[p.pos]
		if op != '+' && op != '-' {
			return left, true
		}
		p.pos++
		right, ok := p.parseTerm()
		if !ok {
			return 0, false
		}
		if op == '+' {
			left += right
		} else {
			left -= right
		}
	}
}

func (p *numParser) parseTerm() (float64, bool) {
	left, ok := p.parseFactor()
	if !ok {
		return 0, false
	}
	for {
		p.skipSpaces()
		if p.pos >= len(p.src) {
			return left, true
		}
		op := p.src[p.pos]
		if op != '*' && op != '/' {
			return left, true
		}
		p.pos++
		right, ok := p.parseFactor()
		if !ok {
			return 0, false
		}
		if op == '*' {
			left *= right
		} else {
			if right == 0 {
				return 0, false
			}
			left /= right
		}
	}
}

func (p *numParser) parseFactor() (float64, bool) {
	p.skipSpaces()
	if p.pos >= len(p.src) {
		return 0, false
	}
	if p.src[p.pos] == '+' {
		p.pos++
		return p.parseFactor()
	}
	if p.src[p.pos] == '-' {
		p.pos++
		v, ok := p.parseFactor()
		return -v, ok
	}
	if p.src[p.pos] == '(' {
		p.pos++
		v, ok := p.parseExpr()
		if !ok {
			return 0, false
		}
		p.skipSpaces()
		if p.pos >= len(p.src) || p.src[p.pos] != ')' {
			return 0, false
		}
		p.pos++
		return v, true
	}
	start := p.pos
	seenDigit := false
	seenDot := false
	for p.pos < len(p.src) {
		c := p.src[p.pos]
		if c >= '0' && c <= '9' {
			seenDigit = true
			p.pos++
		} else if c == '.' && !seenDot {
			seenDot = true
			p.pos++
		} else {
			break
		}
	}
	if !seenDigit {
		return 0, false
	}
	v, err := strconv.ParseFloat(p.src[start:p.pos], 64)
	if err != nil {
		return 0, false
	}
	return v, true
}

// FormatGB formats gigabytes for Classic UI template expansion.
func FormatGB(value float64) string {
	if value >= 100 {
		return fmt.Sprintf("%.0f", value)
	}
	if value >= 10 {
		return fmt.Sprintf("%.1f", value)
	}
	return fmt.Sprintf("%.2f", value)
}
