package runner

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"runtime"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const maxManifestFileBytes = 16 << 20 // 16 MiB

// BundleManifest represents a Classic bundle manifest.json (with resolved pages/*.json).
type BundleManifest struct {
	ID                      string              `json:"id"`
	Version                 string              `json:"version,omitempty"`
	DefaultUsersWorkspace   string              `json:"defaultUsersWorkspace,omitempty"`
	DisplayName             string              `json:"displayName,omitempty"`
	Summary                 string              `json:"summary,omitempty"`
	IconPath                string              `json:"iconPath,omitempty"`
	TextIcon                string              `json:"textIcon,omitempty"`
	DefaultLocalizationCode string              `json:"defaultLocalizationCode,omitempty"`
	HideBundleLoader        bool                `json:"hideBundleLoader,omitempty"`
	Setup                   *SetupSection       `json:"setup,omitempty"`
	Uninstall               *UninstallSection   `json:"uninstall,omitempty"`
	ResultDocument          *ResultDocumentSpec `json:"resultDocument,omitempty"`
	JobServer               *JobServerSpec      `json:"jobServer,omitempty"`
	Prerequisites           *PrerequisitesSpec  `json:"prerequisites,omitempty"`
	Selection               *SelectionSpec      `json:"selection,omitempty"`
	ExitCodeReference       []ExitCodeReference `json:"exitCodeReference,omitempty"`
	Pages                   []BundlePage        `json:"pages,omitempty"`
	PageFiles               []string            `json:"pageFiles,omitempty"`
	Raw                     map[string]any      `json:"-"`
}

// PrerequisitesSpec describes manifest.prerequisites.
type PrerequisitesSpec struct {
	Command     CommandSpec         `json:"command"`
	Executables map[string][]string `json:"executables"`
	KindLabels  map[string]string   `json:"kindLabels,omitempty"`
}

// SelectionSpec describes manifest.selection.
type SelectionSpec struct {
	Field       string   `json:"field"`
	Page        string   `json:"page,omitempty"`
	ClearFields []string `json:"clearFields,omitempty"`
}

// ExitCodeReference describes an entry in manifest.exitCodeReference.
type ExitCodeReference struct {
	Code     int    `json:"code"`
	Title    string `json:"title"`
	Summary  string `json:"summary"`
	Severity string `json:"severity,omitempty"`
}

// SetupSection describes manifest.setup.
type SetupSection struct {
	InitialInstallSizeGB float64            `json:"initialInstallSizeGB,omitempty"`
	ProblemReport        *ProblemReportSpec `json:"problemReport,omitempty"`
	Steps                []SetupStep        `json:"steps,omitempty"`
}

// ProblemReportSpec describes manifest.setup.problemReport.
type ProblemReportSpec struct {
	URL   string `json:"url"`
	Field string `json:"field,omitempty"`
}

// UninstallSection describes manifest.uninstall.
type UninstallSection struct {
	Steps []SetupStep `json:"steps,omitempty"`
}

// JobServerSpec describes manifest.jobServer.
type JobServerSpec struct {
	Command               CommandSpec `json:"command"`
	StartupTimeoutSeconds float64     `json:"startupTimeoutSeconds,omitempty"`
}

// BundlePage represents a Classic manifest page.
type BundlePage struct {
	ID       string        `json:"id"`
	Title    string        `json:"title,omitempty"`
	Summary  string        `json:"summary,omitempty"`
	Sections []PageSection `json:"sections,omitempty"`
}

// PageSection represents a section within a BundlePage.
type PageSection struct {
	ID         string          `json:"id"`
	Title      string          `json:"title,omitempty"`
	DataSource *DataSourceSpec `json:"dataSource,omitempty"`
	Controls   []ControlSpec   `json:"controls,omitempty"`
	Actions    []ActionSpec    `json:"actions,omitempty"`
}

// ConditionSpec mirrors a Classic UI manifest visibility/enablement condition.
type ConditionSpec struct {
	Placeholder        string   `json:"placeholder"`
	Exists             *bool    `json:"exists,omitempty"`
	Equals             *string  `json:"equals,omitempty"`
	NotEquals          *string  `json:"notEquals,omitempty"`
	In                 []string `json:"in,omitempty"`
	NotIn              []string `json:"notIn,omitempty"`
	LessThan           *string  `json:"lessThan,omitempty"`
	LessThanOrEqual    *string  `json:"lessThanOrEqual,omitempty"`
	GreaterThan        *string  `json:"greaterThan,omitempty"`
	GreaterThanOrEqual *string  `json:"greaterThanOrEqual,omitempty"`
}

// ControlOption represents a manifest-declared option on a checkboxGroup, picker, or config setting.
type ControlOption struct {
	ID       string `json:"id"`
	Selected bool   `json:"selected,omitempty"`
}

// RowColumnSpec represents a column declaration on a table control.
type RowColumnSpec struct {
	ID string `json:"id"`
}

// RowSpec represents a static or hydrated row in a Classic UI list/table control.
type RowSpec struct {
	ID     string            `json:"id"`
	Title  string            `json:"title,omitempty"`
	Values map[string]string `json:"values,omitempty"`
	Status string            `json:"status,omitempty"`
}

// RowTemplateSpec describes how items on a table control hydrate into rows.
type RowTemplateSpec struct {
	ID     string            `json:"id,omitempty"`
	Title  string            `json:"title,omitempty"`
	Values map[string]string `json:"values,omitempty"`
	Status string            `json:"status,omitempty"`
}

// ConfigBootstrapScriptSpec describes a script that emits a default config file.
type ConfigBootstrapScriptSpec struct {
	Path      string   `json:"path"`
	Arguments []string `json:"arguments,omitempty"`
}

// ConfigBootstrapSpec describes control.configFile.bootstrap.
type ConfigBootstrapSpec struct {
	Mode   string                     `json:"mode,omitempty"`
	Script *ConfigBootstrapScriptSpec `json:"script,omitempty"`
}

// ControlSpec represents a UI control in a PageSection.
type ControlSpec struct {
	ID          string            `json:"id"`
	Kind        string            `json:"kind,omitempty"`
	PathType    string            `json:"pathType,omitempty"`
	Label       string            `json:"label,omitempty"`
	Value       json.RawMessage   `json:"value,omitempty"`
	Multiple    bool              `json:"multiple,omitempty"`
	Options     []ControlOption   `json:"options,omitempty"`
	Columns     []RowColumnSpec   `json:"columns,omitempty"`
	Rows        []RowSpec         `json:"rows,omitempty"`
	Items       []json.RawMessage `json:"items,omitempty"`
	RowTemplate *RowTemplateSpec  `json:"rowTemplate,omitempty"`
	ConfigFile  *ConfigFileSpec   `json:"configFile,omitempty"`
	Settings    []ConfigSetting   `json:"settings,omitempty"`
	DataSource  *DataSourceSpec   `json:"dataSource,omitempty"`
	RowActions  []ActionSpec      `json:"rowActions,omitempty"`
}

// ConfigFileSpec describes control.configFile.
type ConfigFileSpec struct {
	Path          string               `json:"path"`
	PreviousPaths []string             `json:"previousPaths,omitempty"`
	Bootstrap     *ConfigBootstrapSpec `json:"bootstrap,omitempty"`
}

// ConfigSetting represents a setting within a configEditor control.
type ConfigSetting struct {
	ID           string          `json:"id"`
	Key          string          `json:"key,omitempty"`
	Kind         string          `json:"kind,omitempty"`
	Label        string          `json:"label,omitempty"`
	Value        any             `json:"value,omitempty"`
	DefaultValue *string         `json:"defaultValue,omitempty"`
	MoveContents bool            `json:"moveContents,omitempty"`
	Options      []ControlOption `json:"options,omitempty"`
	DataSource   *DataSourceSpec `json:"dataSource,omitempty"`
}

// ManifestLocation addresses a section, control, or config setting in a manifest.
type ManifestLocation struct {
	PageID    string `json:"pageID"`
	SectionID string `json:"sectionID"`
	ControlID string `json:"controlID,omitempty"`
	SettingID string `json:"settingID,omitempty"`
}

// ActionReference identifies a section action or control row action in a manifest.
type ActionReference struct {
	PageID    string `json:"pageID"`
	SectionID string `json:"sectionID"`
	ControlID string `json:"controlID,omitempty"`
	ActionID  string `json:"actionID"`
}

// LocationKey produces a canonical map key for a ManifestLocation.
func LocationKey(loc ManifestLocation) string {
	var ctrl, setting any
	if loc.ControlID != "" {
		ctrl = loc.ControlID
	}
	if loc.SettingID != "" {
		setting = loc.SettingID
	}
	b, _ := json.Marshal([]any{loc.PageID, loc.SectionID, ctrl, setting})
	return string(b)
}

// IsSafePageFileName validates a manifest page filename (no path traversal or slashes, .json suffix).
func IsSafePageFileName(name string) bool {
	if name == "" || !strings.HasSuffix(name, ".json") {
		return false
	}
	if strings.ContainsAny(name, `/\`) || name == ".." || strings.Contains(name, "..") {
		return false
	}
	return true
}

// StripJSONComments removes // line comments and /* */ block comments outside JSON string literals
// so JSONC bundle manifests (such as gui/examples/WGSExtract/manifest.json) parse cleanly.
func StripJSONComments(input []byte) []byte {
	var out bytes.Buffer
	out.Grow(len(input))
	inString := false
	escaped := false
	for i := 0; i < len(input); i++ {
		c := input[i]
		if inString {
			out.WriteByte(c)
			if escaped {
				escaped = false
			} else if c == '\\' {
				escaped = true
			} else if c == '"' {
				inString = false
			}
			continue
		}
		if c == '"' {
			inString = true
			out.WriteByte(c)
			continue
		}
		if c == '/' && i+1 < len(input) {
			next := input[i+1]
			if next == '/' {
				i += 2
				for i < len(input) && input[i] != '\n' {
					i++
				}
				if i < len(input) && input[i] == '\n' {
					out.WriteByte('\n')
				}
				continue
			}
			if next == '*' {
				out.WriteByte(' ')
				i += 2
				for i+1 < len(input) && !(input[i] == '*' && input[i+1] == '/') {
					if input[i] == '\n' {
						out.WriteByte('\n')
					}
					i++
				}
				if i+1 < len(input) {
					i++ // skip '/'
				}
				continue
			}
		}
		out.WriteByte(c)
	}
	return out.Bytes()
}

// LoadManifestFromRoot loads and parses manifest.json (including JSONC comments and external pages/*.json)
// from bundleRoot using root-confined, no-follow, dataless-checked reads.
func LoadManifestFromRoot(bundleRoot string) (*BundleManifest, error) {
	manifest, err := LoadManifestFromRootWithOptions(context.Background(), bundleRoot, nil)
	return manifest, manifestFolderDiagnostic(bundleRoot, err)
}

// LoadManifestFromRootWithOptions loads manifest.json and pages/*.json strictly confined inside bundleRoot
// without following symlinks and checking online-only cloud metadata before opening content.
func LoadManifestFromRootWithOptions(ctx context.Context, bundleRoot string, isOnlineOnly OnlineOnlyCheckFunc) (*BundleManifest, error) {
	if bundleRoot == "" {
		return nil, errors.New("bundle root is empty")
	}
	rawBytes, err := confined.ReadRegularInRootNoFollow(ctx, bundleRoot, "manifest.json", maxManifestFileBytes, isOnlineOnly)
	if err != nil {
		return nil, fmt.Errorf("read manifest.json: %w", err)
	}
	cleaned := StripJSONComments(rawBytes)

	var rawDoc map[string]any
	if err := json.Unmarshal(cleaned, &rawDoc); err != nil {
		return nil, fmt.Errorf("parse manifest.json: %w", err)
	}

	if rawDoc == nil {
		return nil, errors.New("parse manifest.json: expected an object")
	}

	// If pages is an array of strings ("info-bam.json", ...), load each page file from pages/.
	var pageFiles []string
	var loadedPages []any
	if rawPages, ok := rawDoc["pages"].([]any); ok && len(rawPages) > 0 {
		allStrings := true
		for _, item := range rawPages {
			s, ok := item.(string)
			if !ok {
				allStrings = false
				break
			}
			pageFiles = append(pageFiles, s)
		}
		if allStrings {
			loadedPages = make([]any, 0, len(pageFiles))
			for _, pf := range pageFiles {
				if !IsSafePageFileName(pf) {
					return nil, fmt.Errorf("invalid page file name: %s", pf)
				}
				pb, perr := confined.ReadRegularInRootNoFollow(ctx, bundleRoot, "pages/"+pf, maxManifestFileBytes, isOnlineOnly)
				if perr != nil {
					return nil, fmt.Errorf("read page %s: %w", pf, perr)
				}
				var pageObj map[string]any
				if perr := json.Unmarshal(StripJSONComments(pb), &pageObj); perr != nil {
					return nil, fmt.Errorf("parse page %s: %w", pf, perr)
				}
				if perr := expandSectionIncludes(ctx, bundleRoot, pageObj, isOnlineOnly); perr != nil {
					return nil, fmt.Errorf("expand includes in page %s: %w", pf, perr)
				}
				loadedPages = append(loadedPages, pageObj)
			}
			rawDoc["pageFiles"] = pageFiles
			rawDoc["pages"] = loadedPages
		}
	}

	if rawDoc["defaultLocalizationCode"] == nil || rawDoc["defaultLocalizationCode"] == "" {
		rawDoc["defaultLocalizationCode"] = "en"
	}

	normalizedBytes, err := json.Marshal(rawDoc)
	if err != nil {
		return nil, err
	}
	var manifest BundleManifest
	if err := json.Unmarshal(normalizedBytes, &manifest); err != nil {
		return nil, fmt.Errorf("decode manifest structure: %w", err)
	}
	manifest.Raw = rawDoc
	if manifest.Setup == nil {
		manifest.Setup = &SetupSection{}
	}
	if manifest.Uninstall == nil {
		manifest.Uninstall = &UninstallSection{}
	}
	if manifest.DefaultLocalizationCode == "" {
		manifest.DefaultLocalizationCode = "en"
	}
	if err := ValidateManifestCommands(&manifest); err != nil {
		return nil, err
	}
	return &manifest, nil
}

// ValidateManifestCommands verifies that no command or dataSource executable template
// in manifest interpolates client-controlled placeholders.
func ValidateManifestCommands(manifest *BundleManifest) error {
	if manifest == nil {
		return nil
	}
	if manifest.JobServer != nil && strings.TrimSpace(manifest.JobServer.Command.Executable) != "" {
		if err := ValidateCommandExecutable(manifest.JobServer.Command.Executable); err != nil {
			return fmt.Errorf("jobServer command: %w", err)
		}
	}
	if manifest.Prerequisites != nil && strings.TrimSpace(manifest.Prerequisites.Command.Executable) != "" {
		if err := ValidateCommandExecutable(manifest.Prerequisites.Command.Executable); err != nil {
			return fmt.Errorf("prerequisites command: %w", err)
		}
	}
	for _, page := range manifest.Pages {
		for _, section := range page.Sections {
			if section.DataSource != nil && strings.TrimSpace(section.DataSource.Path) != "" {
				if err := ValidateCommandExecutable(section.DataSource.Path); err != nil {
					return fmt.Errorf("section %s/%s dataSource: %w", page.ID, section.ID, err)
				}
			}
			for _, act := range section.Actions {
				if act.Command != nil && strings.TrimSpace(act.Command.Executable) != "" {
					if err := ValidateCommandExecutable(act.Command.Executable); err != nil {
						return fmt.Errorf("action %s/%s/%s: %w", page.ID, section.ID, act.ID, err)
					}
				}
			}
			for _, ctrl := range section.Controls {
				if ctrl.DataSource != nil && strings.TrimSpace(ctrl.DataSource.Path) != "" {
					if err := ValidateCommandExecutable(ctrl.DataSource.Path); err != nil {
						return fmt.Errorf("control %s/%s/%s dataSource: %w", page.ID, section.ID, ctrl.ID, err)
					}
				}
				for _, act := range ctrl.RowActions {
					if act.Command != nil && strings.TrimSpace(act.Command.Executable) != "" {
						if err := ValidateCommandExecutable(act.Command.Executable); err != nil {
							return fmt.Errorf("rowAction %s/%s/%s/%s: %w", page.ID, section.ID, ctrl.ID, act.ID, err)
						}
					}
				}
				for _, setting := range ctrl.Settings {
					if setting.DataSource != nil && strings.TrimSpace(setting.DataSource.Path) != "" {
						if err := ValidateCommandExecutable(setting.DataSource.Path); err != nil {
							return fmt.Errorf("setting %s/%s/%s/%s dataSource: %w", page.ID, section.ID, ctrl.ID, setting.ID, err)
						}
					}
				}
			}
		}
	}
	return nil
}

// MultiPathControlsFromManifest returns all control IDs with kind=="path" and multiple==true.
func MultiPathControlsFromManifest(manifest *BundleManifest) []string {
	if manifest == nil {
		return nil
	}
	seen := make(map[string]struct{})
	var out []string
	for _, page := range manifest.Pages {
		for _, section := range page.Sections {
			for _, ctrl := range section.Controls {
				if ctrl.Kind == "path" && ctrl.Multiple {
					if _, dup := seen[ctrl.ID]; !dup {
						seen[ctrl.ID] = struct{}{}
						out = append(out, ctrl.ID)
					}
				}
			}
		}
	}
	return out
}

// ResultDocumentSpecFor returns manifest.ResultDocument when it covers action.Command.Executable.
func ResultDocumentSpecFor(manifest *BundleManifest, action ActionSpec) *ResultDocumentSpec {
	if manifest == nil || manifest.ResultDocument == nil || action.Command == nil {
		return nil
	}
	for _, exe := range manifest.ResultDocument.Executables {
		if exe == action.Command.Executable {
			return manifest.ResultDocument
		}
	}
	return nil
}

// ErrActionNotFound indicates the referenced action does not exist in the manifest.
var ErrActionNotFound = errors.New("action not found")

// ErrActionAmbiguous indicates multiple matching actions exist for a reference.
var ErrActionAmbiguous = errors.New("ambiguous action")

// ErrDataSourceNotFound indicates no dataSource exists at the requested manifest location.
var ErrDataSourceNotFound = errors.New("data source not found")

// ResolveActionReference resolves an ActionReference against manifest and optional dynamic rowActions.
func ResolveActionReference(manifest *BundleManifest, ref ActionReference, dynamicActions map[string][]ActionSpec) (ActionSpec, error) {
	if manifest == nil {
		return ActionSpec{}, fmt.Errorf("%w: %s", ErrActionNotFound, ref.ActionID)
	}
	var matches []ActionSpec
	for _, page := range manifest.Pages {
		if page.ID != ref.PageID {
			continue
		}
		for _, section := range page.Sections {
			if section.ID != ref.SectionID {
				continue
			}
			if ref.ControlID == "" {
				for _, act := range section.Actions {
					if act.ID == ref.ActionID {
						matches = append(matches, act)
					}
				}
			} else {
				for _, ctrl := range section.Controls {
					if ctrl.ID != ref.ControlID {
						continue
					}
					loc := ManifestLocation{PageID: page.ID, SectionID: section.ID, ControlID: ctrl.ID}
					rowActions := ctrl.RowActions
					if dynamicActions != nil {
						if dyn, ok := dynamicActions[LocationKey(loc)]; ok {
							rowActions = dyn
						}
					}
					for _, act := range rowActions {
						if act.ID == ref.ActionID {
							matches = append(matches, act)
						}
					}
				}
			}
		}
	}
	if len(matches) == 0 {
		return ActionSpec{}, fmt.Errorf("%w: Unknown action %s in %s/%s", ErrActionNotFound, ref.ActionID, ref.PageID, ref.SectionID)
	}
	if len(matches) > 1 {
		return ActionSpec{}, fmt.Errorf("%w: Ambiguous action %s in %s/%s", ErrActionAmbiguous, ref.ActionID, ref.PageID, ref.SectionID)
	}
	return matches[0], nil
}

// ResolveDataSource resolves the DataSourceSpec declared at a manifest section, control, or config setting.
func ResolveDataSource(manifest *BundleManifest, loc ManifestLocation) (*DataSourceSpec, error) {
	if manifest == nil {
		return nil, fmt.Errorf("%w: manifest not loaded", ErrDataSourceNotFound)
	}
	var section *PageSection
	for i := range manifest.Pages {
		if manifest.Pages[i].ID != loc.PageID {
			continue
		}
		for j := range manifest.Pages[i].Sections {
			if manifest.Pages[i].Sections[j].ID == loc.SectionID {
				section = &manifest.Pages[i].Sections[j]
				break
			}
		}
	}
	if section == nil {
		return nil, fmt.Errorf("%w: Unknown section: %s/%s", ErrDataSourceNotFound, loc.PageID, loc.SectionID)
	}
	if loc.ControlID == "" {
		if section.DataSource == nil {
			return nil, fmt.Errorf("%w: No data source at %s/%s", ErrDataSourceNotFound, loc.PageID, loc.SectionID)
		}
		return section.DataSource, nil
	}
	var ctrl *ControlSpec
	for i := range section.Controls {
		if section.Controls[i].ID == loc.ControlID {
			ctrl = &section.Controls[i]
			break
		}
	}
	if ctrl == nil {
		return nil, fmt.Errorf("%w: Unknown control: %s", ErrDataSourceNotFound, loc.ControlID)
	}
	if loc.SettingID == "" {
		if ctrl.DataSource == nil {
			return nil, fmt.Errorf("%w: No data source at %s/%s/%s", ErrDataSourceNotFound, loc.PageID, loc.SectionID, loc.ControlID)
		}
		return ctrl.DataSource, nil
	}
	for i := range ctrl.Settings {
		if ctrl.Settings[i].ID == loc.SettingID {
			if ctrl.Settings[i].DataSource == nil {
				return nil, fmt.Errorf("%w: No data source at %s.%s", ErrDataSourceNotFound, ctrl.ID, loc.SettingID)
			}
			return ctrl.Settings[i].DataSource, nil
		}
	}
	return nil, fmt.Errorf("%w: Unknown setting: %s.%s", ErrDataSourceNotFound, ctrl.ID, loc.SettingID)
}

// FindConfigEditorControl finds a control with kind=="configEditor" and id==controlID.
func FindConfigEditorControl(manifest *BundleManifest, controlID string) (*ControlSpec, error) {
	if manifest == nil {
		return nil, fmt.Errorf("Unknown settings editor: %s", controlID)
	}
	for i := range manifest.Pages {
		for j := range manifest.Pages[i].Sections {
			for k := range manifest.Pages[i].Sections[j].Controls {
				ctrl := &manifest.Pages[i].Sections[j].Controls[k]
				if ctrl.ID == controlID && ctrl.Kind == "configEditor" {
					return ctrl, nil
				}
			}
		}
	}
	return nil, fmt.Errorf("Unknown settings editor: %s", controlID)
}

// Only local validation/setup entry points add filesystem paths to this error.
// HTTP manifest loaders keep using LoadManifestFromRootWithOptions unchanged.
func manifestFolderDiagnostic(root string, err error) error {
	// Unix resolves accepted bundle roots first; a link error names something inside.
	if err == nil || runtime.GOOS != "windows" {
		return err
	}
	if !errors.Is(err, confined.ErrSymlink) && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	link, target := confined.RootLinkHint(root)
	if link == "" {
		return err
	}
	if target == "" {
		return fmt.Errorf("folder %q is a link; use the real folder instead: %w", link, err)
	}
	return fmt.Errorf("folder %q is a link; use the real path %q: %w", link, target, err)
}

func expandSectionIncludes(ctx context.Context, bundleRoot string, pageObj map[string]any, isOnlineOnly OnlineOnlyCheckFunc) error {
	rawSections, ok := pageObj["sections"].([]any)
	if !ok || len(rawSections) == 0 {
		return nil
	}
	expanded := make([]any, 0, len(rawSections))
	for _, entry := range rawSections {
		secMap, isObj := entry.(map[string]any)
		if !isObj {
			expanded = append(expanded, entry)
			continue
		}
		incFile, hasInc := secMap["sectionInclude"].(string)
		if !hasInc || incFile == "" {
			expanded = append(expanded, entry)
			continue
		}
		if !IsSafePageFileName(incFile) {
			return fmt.Errorf("invalid section include file name: %s", incFile)
		}
		rawBytes, err := confined.ReadRegularInRootNoFollow(ctx, bundleRoot, "sections/"+incFile, maxManifestFileBytes, isOnlineOnly)
		if err != nil {
			return fmt.Errorf("read section include %s: %w", incFile, err)
		}
		text := string(StripJSONComments(rawBytes))
		if params, ok := secMap["includeParams"].(map[string]any); ok {
			for k, v := range params {
				text = strings.ReplaceAll(text, "{{@"+k+"}}", fmt.Sprint(v))
			}
		}
		var parsed any
		if err := json.Unmarshal([]byte(text), &parsed); err != nil {
			return fmt.Errorf("parse section include %s: %w", incFile, err)
		}
		var items []any
		if arr, ok := parsed.([]any); ok {
			items = arr
		} else {
			items = []any{parsed}
		}
		if extraControls, ok := secMap["parentControls"].([]any); ok && len(extraControls) > 0 && len(items) > 0 {
			if first, ok := items[0].(map[string]any); ok {
				existing, _ := first["controls"].([]any)
				afterID, _ := secMap["parentControlsAfter"].(string)
				inserted := false
				if afterID != "" {
					for idx, raw := range existing {
						if ctrl, ok := raw.(map[string]any); ok && ctrl["id"] == afterID {
							merged := make([]any, 0, len(existing)+len(extraControls))
							merged = append(merged, existing[:idx+1]...)
							merged = append(merged, extraControls...)
							merged = append(merged, existing[idx+1:]...)
							first["controls"] = merged
							inserted = true
							break
						}
					}
				}
				if !inserted {
					first["controls"] = append(existing, extraControls...)
				}
			}
		}
		expanded = append(expanded, items...)
	}
	pageObj["sections"] = expanded
	return nil
}
