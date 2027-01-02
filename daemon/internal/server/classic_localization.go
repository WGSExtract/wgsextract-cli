package server

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"

	toml "github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const (
	maxLocaleFileBytes  = 4 << 20 // 4 MiB
	maxIconMapFileBytes = 2 << 20 // 2 MiB
)

func isDesktopStringKey(key string) bool {
	return strings.HasPrefix(key, "app.desktop.") || strings.HasPrefix(key, "app.update.")
}

func flattenTOMLStrings(doc map[string]any, prefix string, out map[string]string) {
	for k, v := range doc {
		fullKey := k
		if prefix != "" {
			fullKey = prefix + "." + k
		}
		switch x := v.(type) {
		case string:
			out[fullKey] = x
		case bool:
			out[fullKey] = strconv.FormatBool(x)
		case map[string]any:
			flattenTOMLStrings(x, fullKey, out)
		}
	}
}

func parseTOMLHeaderKey(raw []byte, wantKey string) (string, bool) {
	inSection := ""
	lines := strings.Split(string(raw), "\n")
	for _, rawLine := range lines {
		line := strings.TrimSpace(rawLine)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		if strings.HasPrefix(line, "[") && strings.HasSuffix(line, "]") {
			inSection = strings.TrimSpace(line[1 : len(line)-1])
			continue
		}
		eq := strings.IndexByte(line, '=')
		if eq <= 0 {
			continue
		}
		key := strings.TrimSpace(line[:eq])
		if strings.HasPrefix(key, `"`) && strings.HasSuffix(key, `"`) && len(key) >= 2 {
			if unq, err := strconv.Unquote(key); err == nil {
				key = unq
			}
		} else if inSection != "" {
			key = inSection + "." + key
		}
		if key != wantKey {
			continue
		}
		val := strings.TrimSpace(line[eq+1:])
		if strings.HasPrefix(val, "true") {
			return "true", true
		}
		if strings.HasPrefix(val, "false") {
			return "false", true
		}
		if strings.HasPrefix(val, `"`) && !strings.HasPrefix(val, `"""`) {
			escaped := false
			for i := 1; i < len(val); i++ {
				if escaped {
					escaped = false
					continue
				}
				if val[i] == '\\' {
					escaped = true
					continue
				}
				if val[i] == '"' {
					if unq, err := strconv.Unquote(val[:i+1]); err == nil {
						return unq, true
					}
					return val[1:i], true
				}
			}
		}
	}
	return "", false
}

func parseTOMLStringTable(raw []byte) map[string]string {
	out := make(map[string]string)
	if len(raw) == 0 {
		return out
	}
	var doc map[string]any
	if err := toml.Unmarshal(raw, &doc); err != nil || doc == nil {
		return out
	}
	flattenTOMLStrings(doc, "", out)
	return out
}

func readOptionalConfinedStringTable(
	ctx context.Context,
	rootDir, relSlash string,
	isOnlineOnly runner.OnlineOnlyCheckFunc,
) map[string]string {
	if rootDir == "" {
		return nil
	}
	raw, err := confined.ReadRegularInRootNoFollow(ctx, rootDir, relSlash, maxLocaleFileBytes, isOnlineOnly)
	if err != nil {
		return nil
	}
	return parseTOMLStringTable(raw)
}

func (s *Server) loadStringTable(ctx context.Context, manifest *runner.BundleManifest, locale, bundleRoot string) map[string]string {
	defaultCode := "en"
	if manifest != nil && manifest.DefaultLocalizationCode != "" {
		defaultCode = manifest.DefaultLocalizationCode
	}
	table := make(map[string]string)
	mergeInto := func(src map[string]string, skipDesktop bool) {
		for k, v := range src {
			if skipDesktop && isDesktopStringKey(k) {
				continue
			}
			table[k] = v
		}
	}

	if s.cfg.RepoResourcesDir != "" {
		mergeInto(readOptionalConfinedStringTable(ctx, s.cfg.RepoResourcesDir, "BuiltinStrings/strings.en.toml", s.cfg.IsOnlineOnlyPath), false)
		if locale != "" && locale != "en" && isValidLocaleCode(locale) {
			mergeInto(readOptionalConfinedStringTable(ctx, s.cfg.RepoResourcesDir, "BuiltinStrings/strings."+locale+".toml", s.cfg.IsOnlineOnlyPath), false)
		}
	}
	if bundleRoot != "" {
		if isValidLocaleCode(defaultCode) {
			mergeInto(readOptionalConfinedStringTable(ctx, bundleRoot, "strings/strings."+defaultCode+".toml", s.cfg.IsOnlineOnlyPath), true)
		}
		if locale != "" && locale != defaultCode && isValidLocaleCode(locale) {
			mergeInto(readOptionalConfinedStringTable(ctx, bundleRoot, "strings/strings."+locale+".toml", s.cfg.IsOnlineOnlyPath), true)
		}
	}
	return table
}

func isValidLocaleCode(code string) bool {
	if code == "" || len(code) > 32 {
		return false
	}
	for i := 0; i < len(code); i++ {
		c := code[i]
		if !((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-') {
			return false
		}
	}
	return true
}

func (s *Server) loadIconMap(ctx context.Context, bundleRoot string) map[string]any {
	merged := make(map[string]any)
	loadInto := func(rootDir, relSlash string) {
		if rootDir == "" {
			return
		}
		raw, err := confined.ReadRegularInRootNoFollow(ctx, rootDir, relSlash, maxIconMapFileBytes, s.cfg.IsOnlineOnlyPath)
		if err != nil {
			return
		}
		var doc map[string]any
		if err := toml.Unmarshal(raw, &doc); err != nil || doc == nil {
			return
		}
		for k, v := range doc {
			merged[k] = v
		}
	}
	if s.cfg.RepoResourcesDir != "" {
		loadInto(s.cfg.RepoResourcesDir, "BuiltinIconMap/iconmap.toml")
	}
	if bundleRoot != "" {
		loadInto(bundleRoot, "iconmap.toml")
	}
	return merged
}

func readLocalesFromConfinedSubdir(
	ctx context.Context,
	rootDir, subDir string,
	readAIFlag bool,
	isOnlineOnly runner.OnlineOnlyCheckFunc,
) []localeOption {
	if rootDir == "" {
		return nil
	}
	canonicalRoot, err := confined.CanonicalRoot(rootDir)
	if err != nil {
		return nil
	}
	rootFD, err := confined.OpenDirNoFollow(canonicalRoot)
	if err != nil {
		return nil
	}
	defer rootFD.Close()

	dirFD, err := confined.OpenChildDirNoFollow(rootFD, subDir)
	if err != nil {
		return nil
	}
	defer dirFD.Close()

	entries, err := dirFD.ReadDir(-1)
	if err != nil {
		return nil
	}
	var out []localeOption
	for _, entry := range entries {
		if entry.IsDir() || entry.Type()&os.ModeSymlink != 0 {
			continue
		}
		m := localeFilePattern.FindStringSubmatch(entry.Name())
		if len(m) != 2 {
			continue
		}
		code := m[1]
		opt := localeOption{Code: code, DisplayName: code}
		raw, rerr := confined.ReadRegularInRootNoFollow(ctx, canonicalRoot, subDir+"/"+entry.Name(), maxLocaleFileBytes, isOnlineOnly)
		if rerr != nil {
			// Skip unreadable, symlinked, or online-only locale files without failing open.
			if errors.Is(rerr, confined.ErrSymlink) || errors.Is(rerr, confined.ErrNotRegular) || errors.Is(rerr, confined.ErrOnlineOnly) {
				continue
			}
			out = append(out, opt)
			continue
		}
		if name, ok := parseTOMLHeaderKey(raw, "language.name"); ok && strings.TrimSpace(name) != "" {
			opt.DisplayName = strings.TrimSpace(name)
		}
		if readAIFlag {
			if rawFlag, ok := parseTOMLHeaderKey(raw, "language.aiTranslated"); ok {
				lower := strings.ToLower(strings.TrimSpace(rawFlag))
				opt.IsAITranslated = lower == "true" || lower == "yes" || lower == "1"
			}
		}
		out = append(out, opt)
	}
	return out
}

func (s *Server) collectLocaleOptions(ctx context.Context, manifest *runner.BundleManifest, bundleRoot string) (string, []localeOption) {
	defaultCode := "en"
	if manifest != nil && manifest.DefaultLocalizationCode != "" {
		defaultCode = manifest.DefaultLocalizationCode
	}
	seen := make(map[string]localeOption)
	if s.cfg.RepoResourcesDir != "" {
		for _, opt := range readLocalesFromConfinedSubdir(ctx, s.cfg.RepoResourcesDir, "BuiltinStrings", false, s.cfg.IsOnlineOnlyPath) {
			seen[opt.Code] = opt
		}
	}
	if bundleRoot != "" {
		for _, opt := range readLocalesFromConfinedSubdir(ctx, bundleRoot, "strings", true, s.cfg.IsOnlineOnlyPath) {
			if prev, exists := seen[opt.Code]; exists {
				if opt.DisplayName == opt.Code && prev.DisplayName != "" {
					opt.DisplayName = prev.DisplayName
				}
			}
			seen[opt.Code] = opt
		}
	}
	if _, hasDef := seen[defaultCode]; !hasDef {
		seen[defaultCode] = localeOption{Code: defaultCode, DisplayName: defaultCode, IsAITranslated: false}
	}
	options := make([]localeOption, 0, len(seen))
	for _, opt := range seen {
		options = append(options, opt)
	}
	sort.Slice(options, func(i, j int) bool {
		if (options[i].Code == defaultCode) != (options[j].Code == defaultCode) {
			return options[i].Code == defaultCode
		}
		left, right := strings.ToLower(options[i].DisplayName), strings.ToLower(options[j].DisplayName)
		if left != right {
			return left < right
		}
		return options[i].Code < options[j].Code
	})
	return defaultCode, options
}

func preferredLocalesFromHeader(header string) []string {
	if strings.TrimSpace(header) == "" {
		return nil
	}
	type entry struct {
		tag string
		q   float64
		idx int
	}
	var entries []entry
	for idx, raw := range strings.Split(header, ",") {
		parts := strings.Split(raw, ";")
		tag := strings.TrimSpace(parts[0])
		if tag == "" || tag == "*" {
			continue
		}
		q := 1.0
		for _, param := range parts[1:] {
			p := strings.TrimSpace(param)
			if len(p) > 2 && strings.EqualFold(p[:2], "q=") {
				if parsed, err := strconv.ParseFloat(p[2:], 64); err == nil {
					q = parsed
				} else {
					q = 0
				}
			}
		}
		if q > 0 {
			entries = append(entries, entry{tag: tag, q: q, idx: idx})
		}
	}
	sort.Slice(entries, func(i, j int) bool {
		if entries[i].q != entries[j].q {
			return entries[i].q > entries[j].q
		}
		return entries[i].idx < entries[j].idx
	})
	out := make([]string, len(entries))
	for i, e := range entries {
		out[i] = e.tag
	}
	return out
}

func matchLocalizationCode(preferred []string, options []localeOption) string {
	for _, want := range preferred {
		lowerWant := strings.ToLower(strings.ReplaceAll(want, "_", "-"))
		for _, opt := range options {
			if strings.ToLower(strings.ReplaceAll(opt.Code, "_", "-")) == lowerWant {
				return opt.Code
			}
		}
		base, _, _ := strings.Cut(lowerWant, "-")
		if base != "" {
			for _, opt := range options {
				optBase, _, _ := strings.Cut(strings.ToLower(strings.ReplaceAll(opt.Code, "_", "-")), "-")
				if optBase == base {
					return opt.Code
				}
			}
		}
	}
	return ""
}

func layoutDirectionFrom(v string) string {
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "rtl", "right-to-left", "righttoleft":
		return "rtl"
	default:
		return "ltr"
	}
}

func tblOr(table map[string]string, key, fallback string) string {
	if v, ok := table[key]; ok {
		return v
	}
	return fallback
}

func prefixSubmap(table map[string]string, prefix string) map[string]string {
	out := make(map[string]string)
	for k, v := range table {
		if strings.HasPrefix(k, prefix) {
			out[strings.TrimPrefix(k, prefix)] = v
		}
	}
	return out
}

// localizationLabels delegates to the generated label table shared with gui/app/shared/localization.ts.
func localizationLabels(table map[string]string) map[string]any {
	return buildClassicLocalizationLabels(table)
}

func deepCloneMap(src map[string]any) map[string]any {
	if src == nil {
		return map[string]any{}
	}
	b, err := json.Marshal(src)
	if err != nil {
		return map[string]any{}
	}
	var out map[string]any
	if err := json.Unmarshal(b, &out); err != nil || out == nil {
		return map[string]any{}
	}
	return out
}

func localizeStringField(m map[string]any, table map[string]string, fields ...string) {
	for _, f := range fields {
		if v, ok := m[f].(string); ok {
			if tr, found := table[v]; found {
				m[f] = tr
			}
		}
	}
}

func localizeManifestRaw(raw map[string]any, table map[string]string) map[string]any {
	m := deepCloneMap(raw)
	localizeStringField(m, table, "displayName", "summary")
	if setup, ok := m["setup"].(map[string]any); ok && setup != nil {
		if steps, ok := setup["steps"].([]any); ok {
			for _, st := range steps {
				if sm, ok := st.(map[string]any); ok && sm != nil {
					localizeStringField(sm, table, "label")
				}
			}
		}
	} else {
		m["setup"] = map[string]any{"steps": []any{}}
	}
	if _, ok := m["uninstall"].(map[string]any); !ok {
		m["uninstall"] = map[string]any{"steps": []any{}}
	}
	if sel, ok := m["selection"].(map[string]any); ok && sel != nil {
		localizeStringField(sel, table, "tooltip", "clearTitle")
	}
	if prereq, ok := m["prerequisites"].(map[string]any); ok && prereq != nil {
		if kl, ok := prereq["kindLabels"].(map[string]any); ok && kl != nil {
			for k, v := range kl {
				if sv, ok := v.(string); ok {
					if tr, found := table[sv]; found {
						kl[k] = tr
					}
				}
			}
		}
	}
	if pages, ok := m["pages"].([]any); ok {
		for _, p := range pages {
			pm, ok := p.(map[string]any)
			if !ok || pm == nil {
				continue
			}
			localizeStringField(pm, table, "title", "summary", "headerTitle", "sidebarGroup", "tabGroupTitle")
			if sections, ok := pm["sections"].([]any); ok {
				for _, sec := range sections {
					sm, ok := sec.(map[string]any)
					if !ok || sm == nil {
						continue
					}
					localizeStringField(sm, table, "title", "subtitle")
					if ctrls, ok := sm["controls"].([]any); ok {
						for _, c := range ctrls {
							if cm, ok := c.(map[string]any); ok && cm != nil {
								localizeControlMap(cm, table)
							}
						}
					}
					if acts, ok := sm["actions"].([]any); ok {
						for _, a := range acts {
							if am, ok := a.(map[string]any); ok && am != nil {
								localizeActionMap(am, table)
							}
						}
					}
				}
			}
		}
	} else {
		m["pages"] = []any{}
	}
	m["exitCodeReference"] = effectiveExitCodeReference(m["exitCodeReference"], table)
	return m
}

func localizeControlMap(cm map[string]any, table map[string]string) {
	localizeStringField(cm, table, "label", "placeholder", "tooltip", "emptyText", "rowHeader", "installTooltip", "missingTooltip", "unavailableTooltip")
	if opts, ok := cm["options"].([]any); ok {
		for _, o := range opts {
			if om, ok := o.(map[string]any); ok && om != nil {
				localizeStringField(om, table, "title", "tooltip", "description", "group", "category", "groupTooltip", "categoryTooltip", "disabledTooltip")
			}
		}
	}
	if cols, ok := cm["columns"].([]any); ok {
		for _, col := range cols {
			if colm, ok := col.(map[string]any); ok && colm != nil {
				localizeStringField(colm, table, "title", "tooltip")
			}
		}
	}
	if rows, ok := cm["rows"].([]any); ok {
		for _, row := range rows {
			if rm, ok := row.(map[string]any); ok && rm != nil {
				localizeRowMap(rm, table)
			}
		}
	}
	if rt, ok := cm["rowTemplate"].(map[string]any); ok && rt != nil {
		localizeRowMap(rt, table)
	}
	if racts, ok := cm["rowActions"].([]any); ok {
		for _, a := range racts {
			if am, ok := a.(map[string]any); ok && am != nil {
				localizeActionMap(am, table)
			}
		}
	}
	if hr, ok := cm["hideRows"].(map[string]any); ok && hr != nil {
		localizeStringField(hr, table, "label", "tooltip")
	}
	if tabs, ok := cm["tabs"].([]any); ok {
		for _, t := range tabs {
			if tm, ok := t.(map[string]any); ok && tm != nil {
				localizeStringField(tm, table, "label")
			}
		}
	}
	if gb, ok := cm["groupBy"].(map[string]any); ok && gb != nil {
		if labels, ok := gb["labels"].(map[string]any); ok && labels != nil {
			for k, v := range labels {
				if s, ok := v.(string); ok {
					if translated, found := table[s]; found {
						labels[k] = translated
					}
				}
			}
		}
	}
	if settings, ok := cm["settings"].([]any); ok {
		for _, st := range settings {
			if stm, ok := st.(map[string]any); ok && stm != nil {
				localizeStringField(stm, table, "label", "placeholder", "tooltip")
				if opts, ok := stm["options"].([]any); ok {
					for _, o := range opts {
						if om, ok := o.(map[string]any); ok && om != nil {
							localizeStringField(om, table, "title", "tooltip", "description", "group", "category", "groupTooltip", "categoryTooltip", "disabledTooltip")
						}
					}
				}
			}
		}
	}
	if notes, ok := cm["footnotes"].([]any); ok {
		for _, n := range notes {
			if nm, ok := n.(map[string]any); ok && nm != nil {
				localizeStringField(nm, table, "text")
			}
		}
	}
}

func localizeRowMap(rm map[string]any, table map[string]string) {
	localizeStringField(rm, table, "title", "status", "tooltip")
	if tags, ok := rm["tags"].([]any); ok {
		for _, t := range tags {
			if tm, ok := t.(map[string]any); ok && tm != nil {
				localizeStringField(tm, table, "title")
			}
		}
	}
}

func localizeActionMap(am map[string]any, table map[string]string) {
	localizeStringField(am, table, "title", "advancedTitle", "tooltip", "disabledTooltip")
	if conf, ok := am["confirm"].(map[string]any); ok && conf != nil {
		localizeStringField(conf, table, "title", "message", "confirmButtonTitle", "cancelButtonTitle", "requiredText", "prompt")
	}
}

func effectiveExitCodeReference(raw any, table map[string]string) []map[string]any {
	byCode := map[int]map[string]any{
		1: {
			"code":     1,
			"title":    tblOr(table, "exitCodes.default.1.title", "General command failure"),
			"summary":  tblOr(table, "exitCodes.default.1.summary", "The command reported a generic failure. Review the output for details."),
			"severity": "error",
		},
		2: {
			"code":     2,
			"title":    tblOr(table, "exitCodes.default.2.title", "Command-line usage error"),
			"summary":  tblOr(table, "exitCodes.default.2.summary", "The command arguments were not accepted. Check required inputs, paths, and selected options before running again."),
			"severity": "error",
		},
		126: {
			"code":     126,
			"title":    tblOr(table, "exitCodes.default.126.title", "Command found but not executable"),
			"summary":  tblOr(table, "exitCodes.default.126.summary", "The command or script exists but could not be executed. Check file permissions and whether setup completed successfully."),
			"severity": "error",
		},
		127: {
			"code":     127,
			"title":    tblOr(table, "exitCodes.default.127.title", "Command not found"),
			"summary":  tblOr(table, "exitCodes.default.127.summary", "The command runner could not find the executable. Run setup for this bundle and verify the runtime workspace exists."),
			"severity": "error",
		},
		130: {
			"code":     130,
			"title":    tblOr(table, "exitCodes.default.130.title", "Command cancelled"),
			"summary":  tblOr(table, "exitCodes.default.130.summary", "The command was interrupted by the user. Any partial output or temporary files may need to be cleaned up before retrying."),
			"severity": "warning",
		},
	}
	if overrides, ok := raw.([]any); ok {
		for _, item := range overrides {
			m, ok := item.(map[string]any)
			if !ok || m == nil {
				continue
			}
			var code int
			switch c := m["code"].(type) {
			case float64:
				code = int(c)
			case int:
				code = c
			default:
				continue
			}
			cp := deepCloneMap(m)
			cp["code"] = code
			if _, hasSev := cp["severity"].(string); !hasSev {
				cp["severity"] = "error"
			}
			localizeStringField(cp, table, "title", "summary")
			byCode[code] = cp
		}
	}
	codes := make([]int, 0, len(byCode))
	for c := range byCode {
		codes = append(codes, c)
	}
	sort.Ints(codes)
	out := make([]map[string]any, len(codes))
	for i, c := range codes {
		out[i] = byCode[c]
	}
	return out
}

func (s *Server) initialManifestBootstrapValues(
	manifest *runner.BundleManifest,
	bundleRoot string,
	bundleState map[string]any,
) (configFilePaths map[string]string, configValues map[string]any, fieldValues map[string]any, checkedOptions map[string][]string, configWarnings []string) {
	configFilePaths = make(map[string]string)
	configValues = make(map[string]any)
	fieldValues = make(map[string]any)
	checkedOptions = make(map[string][]string)
	configWarnings = []string{}

	savedConfigPaths, _ := bundleState["configFilePaths"].(map[string]any)
	wsDir := s.activeWorkspaceDir()

	if manifest != nil {
		for _, page := range manifest.Pages {
			for _, section := range page.Sections {
				for _, ctrl := range section.Controls {
					if ctrl.Kind != "configEditor" {
						continue
					}
					// Classic looks values up by editor and setting ID, not by config.toml key.
					for _, setting := range ctrl.Settings {
						configValues[ctrl.ID+"."+setting.ID] = settingDefault(setting)
					}
					if ctrl.ConfigFile != nil && ctrl.ConfigFile.Path != "" {
						reqPath := ""
						if savedConfigPaths != nil {
							if sp, ok := savedConfigPaths[ctrl.ID].(string); ok {
								reqPath = sp
							}
						}
						target, herr := resolveClassicConfigPath(&ctrl, reqPath, bundleRoot, wsDir, s.cfg.AppSupportDir)
						if herr != nil {
							target, _ = resolveClassicConfigPath(&ctrl, "", bundleRoot, wsDir, s.cfg.AppSupportDir)
						}
						if target != "" {
							configFilePaths[ctrl.ID] = target
							doc, rerr := readConfigTOMLDoc(target)
							if rerr != nil {
								configWarnings = append(configWarnings, "Could not read settings file "+filepath.Base(target)+": "+rerr.Error())
							} else {
								for _, setting := range ctrl.Settings {
									if val, exists := doc[configSettingKey(setting)]; exists {
										configValues[ctrl.ID+"."+setting.ID] = val
									}
								}
							}
						}
					}
				}
			}
		}
	}

	if savedFV, ok := bundleState["fieldValues"].(map[string]any); ok {
		for k, v := range savedFV {
			fieldValues[k] = v
		}
	}
	applySettingsToFields(manifest, configValues, fieldValues)
	if savedCO, ok := bundleState["checkedOptions"].(map[string]any); ok {
		for k, v := range savedCO {
			switch arr := v.(type) {
			case []any:
				list := make([]string, 0, len(arr))
				for _, item := range arr {
					if sv, ok := item.(string); ok {
						list = append(list, sv)
					}
				}
				checkedOptions[k] = list
			case []string:
				checkedOptions[k] = append([]string(nil), arr...)
			}
		}
	}
	return configFilePaths, configValues, fieldValues, checkedOptions, configWarnings
}

func configSettingKey(setting runner.ConfigSetting) string {
	if setting.Key != "" {
		return setting.Key
	}
	return setting.ID
}

func settingDefault(setting runner.ConfigSetting) any {
	if setting.Value != nil {
		return setting.Value
	}
	return ""
}

// applySettingsToFields fills page fields that repeat a setting, such as the library folder on Reference
// Genomes. The settings file wins over a value saved in the page state.
func applySettingsToFields(manifest *runner.BundleManifest, configValues, fieldValues map[string]any) {
	if manifest == nil {
		return
	}
	fields := make(map[string]struct{})
	var editors []runner.ControlSpec
	for _, page := range manifest.Pages {
		for _, section := range page.Sections {
			for _, ctrl := range section.Controls {
				switch ctrl.Kind {
				case "text", "path", "dropdown", "toggle", "hidden":
					fields[ctrl.ID] = struct{}{}
				case "configEditor":
					editors = append(editors, ctrl)
				}
			}
		}
	}
	for _, editor := range editors {
		for _, setting := range editor.Settings {
			for _, id := range []string{configSettingKey(setting), setting.ID} {
				if _, ok := fields[id]; ok {
					fieldValues[id] = configValues[editor.ID+"."+setting.ID]
				}
			}
		}
	}
}
