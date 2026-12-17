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
		if options[i].Code == defaultCode {
			return true
		}
		if options[j].Code == defaultCode {
			return false
		}
		return strings.ToLower(options[i].DisplayName) < strings.ToLower(options[j].DisplayName)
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

// localizationLabels matches gui/app/shared/localization.ts localizationLabels() so the shipped
// Classic client renders cleanly without missing keys (including labels.layoutDirection).
func localizationLabels(table map[string]string) map[string]any {
	desktopStrings := make(map[string]string)
	for k, v := range table {
		if isDesktopStringKey(k) {
			desktopStrings[k] = v
		}
	}
	tagLabels := prefixSubmap(table, "library.tags.")
	tagLabels["recommended"] = tblOr(table, "library.tags.recommended", "Recommended")
	tagLabels["mandatory"] = tblOr(table, "library.tags.mandatory", "Mandatory")
	tagLabels["pre-installed"] = tblOr(table, "library.tags.preInstalled", "Pre-Installed")
	tagLabels["optional"] = tblOr(table, "library.tags.optional", "Optional")

	return map[string]any{
		"desktopStrings":                         desktopStrings,
		"standardOptionsSectionTitle":            tblOr(table, "app.standardOptions.title", "Standard UI Options"),
		"languageSectionTitle":                   tblOr(table, "language.setting.title", "Interface Language"),
		"languagePickerLabel":                    tblOr(table, "language.setting.label", "Language"),
		"languageSearchPlaceholder":              tblOr(table, "language.setting.searchPlaceholder", "Search languages"),
		"languageSystemDefaultLabel":             tblOr(table, "language.setting.systemDefault", "Use system default"),
		"languageAITranslatedLabel":              tblOr(table, "language.setting.aiTranslated", "AI translated"),
		"iconSetPickerLabel":                     tblOr(table, "app.iconSet.label", "Icons"),
		"iconSetSwiftSymbolsLabel":               tblOr(table, "app.iconSet.sfSymbols", "SF Symbols"),
		"iconSetBootstrapIconsLabel":             tblOr(table, "app.iconSet.bootstrapIcons", "Bootstrap Icons"),
		"iconSetEmojiLabel":                      tblOr(table, "app.iconSet.emoji", "Emoji"),
		"colorThemePickerLabel":                  tblOr(table, "app.colorTheme.label", "Theme"),
		"colorThemeSystemLabel":                  tblOr(table, "app.colorTheme.system", "System"),
		"colorThemeLightLabel":                   tblOr(table, "app.colorTheme.light", "Light"),
		"colorThemeDarkLabel":                    tblOr(table, "app.colorTheme.dark", "Dark"),
		"webUIFontPickerLabel":                   tblOr(table, "app.webUIFont.label", "Web Font"),
		"webUIFontSystemLabel":                   tblOr(table, "app.webUIFont.system", "Current priority"),
		"webUIFontSFProLabel":                    tblOr(table, "app.webUIFont.sfPro", "SF Pro when available"),
		"networkTitle":                           tblOr(table, "app.network.title", "Network & Privacy"),
		"networkConfirmSetup":                    tblOr(table, "app.network.confirmSetup", "Low network mode is active. Run setup and allow large downloads?"),
		"networkConsentQuestion":                 tblOr(table, "app.network.consentQuestion", "Go online to set up this app?"),
		"networkConsentDetail":                   tblOr(table, "app.network.consentDetail", "OK lets setup download tools and public reference data and allows update checks. On limited connections, start setup yourself. Not now keeps startup offline and turns off update checks. You can still start downloads or block all network access in Settings."),
		"networkNotNow":                          tblOr(table, "app.network.notNow", "Not now"),
		"networkSaveError":                       tblOr(table, "app.network.saveError", "Could not save network settings. Try again."),
		"networkMode":                            tblOr(table, "app.network.mode", "Network mode"),
		"nextUIClassicLabel":                     tblOr(table, "app.next.classic", "Classic"),
		"nextUIPreferenceLabel":                  tblOr(table, "app.next.interface", "Interface"),
		"nextUIPreviewLabel":                     tblOr(table, "app.next.preview", "New interface"),
		"uiSwitchBusyLabel":                      tblOr(table, "app.next.switchBusy", "Finish the current setup or wait for jobs to start before switching."),
		"uiSwitchDetachError":                    tblOr(table, "app.next.switchDetachError", "Could not switch without interrupting running jobs. Try again."),
		"uiSwitchHelp":                           tblOr(table, "app.next.switchHelp", "Running jobs keep going."),
		"uiSwitchNewLabel":                       tblOr(table, "app.next.switchNew", "Switch to new"),
		"uiSwitchOnceLabel":                      tblOr(table, "app.next.switchOnce", "Switch once"),
		"uiSwitchSaveError":                      tblOr(table, "app.next.switchSaveError", "The interface preference wasn’t saved."),
		"networkAllowUpdateChecks":               tblOr(table, "app.network.allowUpdateChecks", "Allow check for updates"),
		"networkAllowUpdateChecksTooltip":        tblOr(table, "app.network.allowUpdateChecksTooltip", "Check GitHub for a newer version of the app at launch and when setup runs. File > Check for Updates... still works while this is off. Unavailable while Network mode is Off."),
		"networkModeTooltip":                     tblOr(table, "app.network.modeTooltip", "Automatic uses Low on metered, constrained, or unknown connections. Otherwise, Full is used and means no restrictions. Low requires confirmation for large downloads. Off blocks all network access, including the update checks at startup and during setup. To stop only the update checks, turn off Allow check for updates."),
		"networkOffBadgeTitle":                   tblOr(table, "app.network.offBadge.title", "NETWORK OFF"),
		"networkOffBadgeTooltip":                 tblOr(table, "app.network.offBadge.tooltip", "Network mode is Off, so the app makes no network requests. Change it under Setup in Settings."),
		"networkModeAutomatic":                   tblOr(table, "app.network.modeAutomatic", "Automatic"),
		"networkModeFull":                        tblOr(table, "app.network.modeFull", "Full"),
		"networkModeLow":                         tblOr(table, "app.network.modeLow", "Low"),
		"networkModeOff":                         tblOr(table, "app.network.modeOff", "Off"),
		"uiModeLabel":                            tblOr(table, "app.uiMode.label", "Mode"),
		"uiModeBasicLabel":                       tblOr(table, "app.uiMode.basic", "Basic"),
		"uiModeAdvancedLabel":                    tblOr(table, "app.uiMode.advanced", "Advanced"),
		"uiModeBasicTooltip":                     tblOr(table, "app.uiMode.basic.tooltip", "Show the common tasks, with recommended settings chosen for you."),
		"uiModeAdvancedTooltip":                  tblOr(table, "app.uiMode.advanced.tooltip", "Show every feature and option."),
		"layoutDirection":                        layoutDirectionFrom(table["language.layoutDirection"]),
		"certificationStrings":                   prefixSubmap(table, "certification."),
		"viewerTitle":                            tblOr(table, "viewer.title", "Genome viewer"),
		"viewerStrings":                          prefixSubmap(table, "viewer."),
		"jobHistoryStrings":                      prefixSubmap(table, "app.jobHistory."),
		"workingCopyStrings":                     prefixSubmap(table, "app.workingCopy."),
		"nextSettingsStrings":                    prefixSubmap(table, "app.nextSettings."),
		"nextSetupStrings":                       prefixSubmap(table, "app.nextSetup."),
		"geneTitle":                              tblOr(table, "gene.title", "Gene page"),
		"geneStrings":                            prefixSubmap(table, "gene."),
		"terminalMainTabTitle":                   tblOr(table, "app.terminal.mainTab.title", "Jobs"),
		"terminalRunningCountFormat":             tblOr(table, "app.terminal.runningCount.format", "%{title} · %{count} running"),
		"jobsEmptyLabel":                         tblOr(table, "app.jobs.empty", "No jobs to show yet."),
		"jobsHistoryLabel":                       tblOr(table, "app.jobs.history", "Run history"),
		"jobsHistoryCardUnavailable":             tblOr(table, "app.jobs.history.cardUnavailable", "This run’s result card is no longer available."),
		"jobsColumnJobLabel":                     tblOr(table, "app.jobs.column.job", "Job"),
		"jobsColumnStatusLabel":                  tblOr(table, "app.jobs.column.status", "Status"),
		"jobsColumnStartedLabel":                 tblOr(table, "app.jobs.column.started", "Started"),
		"jobsColumnFileLabel":                    tblOr(table, "app.jobs.column.file", "File"),
		"jobsColumnActionsLabel":                 tblOr(table, "app.jobs.column.actions", "Actions"),
		"jobsStatusQueuedLabel":                  tblOr(table, "app.jobs.status.queued", "Queued"),
		"jobsStatusRunningLabel":                 tblOr(table, "app.jobs.status.running", "Running"),
		"jobsStatusSucceededLabel":               tblOr(table, "app.jobs.status.succeeded", "Succeeded"),
		"jobsStatusWarningLabel":                 tblOr(table, "app.jobs.status.warning", "Finished with warnings"),
		"jobsStatusWarningOneFormat":             tblOr(table, "app.jobs.status.warning.one", "Completed · %{count} warning"),
		"jobsStatusWarningManyFormat":            tblOr(table, "app.jobs.status.warning.other", "Completed · %{count} warnings"),
		"jobsStatusFailedLabel":                  tblOr(table, "app.jobs.status.failed", "Failed"),
		"jobsStatusCancelledLabel":               tblOr(table, "app.jobs.status.cancelled", "Cancelled"),
		"jobsStatusUnknownLabel":                 tblOr(table, "app.jobs.status.unknown", "Status unknown"),
		"jobsStopAccessibleLabel":                tblOr(table, "app.jobs.stop.accessibleLabel", "Stop job: %{title}…"),
		"jobsStopActionLabel":                    tblOr(table, "app.jobs.stop.action", "Stop job…"),
		"jobsDeleteActionLabel":                  tblOr(table, "app.jobs.delete.action", "Delete"),
		"jobsDeleteDisabledLabel":                tblOr(table, "app.jobs.delete.disabled", "Check jobs in the list first."),
		"jobsDeleteTooltip":                      tblOr(table, "app.jobs.delete.tooltip", "Remove the checked jobs from the list. Their output files are kept."),
		"jobsSelectAllLabel":                     tblOr(table, "app.jobs.selectAll.label", "Check all the jobs listed"),
		"jobsStopConfirmLabel":                   tblOr(table, "app.jobs.stop.confirmButton", "Stop job"),
		"jobsStopConfirmationTitle":              tblOr(table, "app.jobs.stop.confirmTitle", "Stop job?"),
		"jobsStopFailedLabel":                    tblOr(table, "app.jobs.stop.failed", "Could not request a stop."),
		"jobsStopFileMessage":                    tblOr(table, "app.jobs.stop.fileMessage", "Stop “%{title}” for %{file}?"),
		"jobsStopMessage":                        tblOr(table, "app.jobs.stop.message", "Stop “%{title}”?"),
		"jobsMessagesLabel":                      tblOr(table, "app.jobs.messages", "Messages"),
		"terminalCommandOutputLabel":             tblOr(table, "app.terminal.commandOutput.label", "Command output"),
		"terminalShowOutputLabel":                tblOr(table, "app.terminal.showOutput.label", "Show Command Output"),
		"terminalHideOutputLabel":                tblOr(table, "app.terminal.hideOutput.label", "Hide Command Output"),
		"sidebarShowLabel":                       tblOr(table, "app.sidebar.show.label", "Show Sidebar"),
		"sidebarHideLabel":                       tblOr(table, "app.sidebar.hide.label", "Hide Sidebar"),
		"openBundleWorkspaceTitle":               tblOr(table, "actions.settings.settings-paths.open-bundle-workspace.title", "Open App Data Folder"),
		"openBundleWorkspaceTooltip":             tblOr(table, "actions.settings.settings-paths.open-bundle-workspace.tooltip", "Open the app’s internal data folder."),
		"workspaceLocationTitle":                 tblOr(table, "app.workspaceLocation.title", "Users Workspace Location"),
		"workspaceLocationFolderLabel":           tblOr(table, "app.workspaceLocation.folder.label", "Change {{usersWorkspace}}"),
		"workspaceLocationCurrentLabel":          tblOr(table, "app.workspaceLocation.current.label", "Current {{usersWorkspace}}"),
		"workspaceLocationUseDefaultTitle":       tblOr(table, "app.workspaceLocation.useDefault.title", "Use Default"),
		"workspaceLocationNote":                  tblOr(table, "app.workspaceLocation.note", "Holds the settings file and the default location for folders you manage. Moving this workspace moves everything still in it. Folders already moved out of the workspace stay where they are. Allows you to manage where large folders of data are placed in your system."),
		"cloudOutputAdvice":                      tblOr(table, "app.storage.cloudOutputAdvice", "This folder appears to sync to the cloud. Write to a non-synced folder, then copy finished files here if needed."),
		"cloudWorkloadAdvice":                    tblOr(table, "app.storage.cloudWorkloadAdvice", "This folder appears to sync to the cloud. Choose a non-synced local SSD with plenty of free space."),
		"storageSummaryTitle":                    tblOr(table, "app.storage.title", "Storage Used"),
		"storageTotalLabel":                      tblOr(table, "app.storage.total", "Total"),
		"storageAppDataLabel":                    tblOr(table, "app.storage.appData", "GUI App Data"),
		"storageRuntimeLabel":                    tblOr(table, "app.storage.runtime", "Pixi & CLI"),
		"storageWorkspaceLabel":                  tblOr(table, "app.storage.workspace", "Users Workspace"),
		"storageCalculatingLabel":                tblOr(table, "app.storage.calculating", "Calculating..."),
		"workspaceLocationMoveTitle":             tblOr(table, "app.workspaceLocation.move.title", "Move"),
		"workspaceLocationMoveConfirm":           tblOr(table, "app.workspaceLocation.move.confirm", "Move the users workspace and everything in it to %{path}? Running actions are stopped."),
		"workspaceLocationMovingFormat":          tblOr(table, "app.workspaceLocation.moving.format", "Moving: %{percent}%"),
		"workspaceLocationCancelTitle":           tblOr(table, "app.workspaceLocation.cancel.title", "Cancel"),
		"workspaceLocationFolderMoveConfirm":     tblOr(table, "app.workspaceLocation.folderMove.confirm", "Move what is in %{from} to %{path}? Running actions are stopped. Change Setting Only leaves it where it is."),
		"workspaceLocationSettingOnlyTitle":      tblOr(table, "app.workspaceLocation.settingOnly.title", "Change Setting Only"),
		"workspaceMoveBusy":                      tblOr(table, "app.workspaceLocation.error.busy", "The workspace is in use. Finish running commands, saves or other moves, then try again."),
		"workspaceMoveInProgress":                tblOr(table, "app.workspaceLocation.error.inProgress", "The workspace is being moved. Try again when the move has finished."),
		"workspaceMoveSettingsLocked":            tblOr(table, "app.workspaceLocation.error.settingsLocked", "The settings file is locked. Finish saving settings, then try the move again."),
		"workspaceMoveStale":                     tblOr(table, "app.workspaceLocation.error.stale", "Another window moved the workspace. Reopen the app before using it."),
		"workspaceMoveProtectedFolder":           tblOr(table, "app.workspaceLocation.error.protectedFolder", "This folder contains app data and cannot be moved."),
		"workspaceLocationRemainingSourceFormat": tblOr(table, "app.workspaceLocation.remainingSource.format", "The new location is active. The original folder was kept at %{path}. Check it for files that arrived or changed during the move before deleting it to free space."),
		"terminalCopyTextLabel":                  tblOr(table, "app.terminal.copyText.label", "Copy terminal text"),
		"terminalCopiedTextLabel":                tblOr(table, "app.terminal.copiedText.label", "Copied!"),
		"setupTitle":                             tblOr(table, "app.setup.status.title", "Setup"),
		"setupBundleChanged":                     tblOr(table, "app.setup.bundleChanged", "The active app changed. Open Setup again."),
		"bundleStateStale":                       tblOr(table, "app.bundle.stateStale", "The app changed in another window — reload to continue."),
		"setupRunButtonTitle":                    tblOr(table, "app.setup.runButton.title", "Run Setup"),
		"setupRerunButtonTitle":                  tblOr(table, "app.setup.rerunButton.title", "Rerun Setup"),
		"setupPromptBodyFormat":                  tblOr(table, "app.setup.prompt.bodyFormat", "Do you want to run setup? %{app} will probably not work properly without running setup."),
		"setupPromptAppNameFallback":             tblOr(table, "app.setup.prompt.appNameFallback", "This app"),
		"setupInitialInstallSizeFormat":          tblOr(table, "app.setup.initialInstallSize.format", "Initial setup will install about %{size} GB."),
		"setupDiskSpaceCheckingTitle":            tblOr(table, "app.setup.diskSpace.checking", "Checking available disk space..."),
		"setupDiskSpaceCheckFailedFormat":        tblOr(table, "app.setup.diskSpace.checkFailedFormat", "Could not check available disk space: %{error}"),
		"setupRunningTitle":                      tblOr(table, "app.setup.status.running", "Running setup..."),
		"setupNoStepsTitle":                      tblOr(table, "app.setup.status.none", "No setup steps are needed."),
		"setupStatusReadyTitle":                  tblOr(table, "app.setup.status.ready", "Review and run the setup steps."),
		"setupStatusOkTitle":                     tblOr(table, "app.setup.status.ok", "Setup completed successfully."),
		"setupStatusFailedTitle":                 tblOr(table, "app.setup.status.failed", "Setup failed. Review command output for details."),
		"setupToolLabel":                         tblOr(table, "app.setup.tool.label", "Tool"),
		"setupVersionLabel":                      tblOr(table, "app.setup.version.label", "Version"),
		"appVersionDevLabel":                     tblOr(table, "app.version.dev", "Dev"),
		"appVersionDevTooltip":                   tblOr(table, "app.version.devTooltip", "A development build from a source checkout, based on release %{version}. It always counts as out of date."),
		"appVersionOutOfDateTooltip":             tblOr(table, "app.version.outOfDateTooltip", "A newer version is available. Use File > Check for Updates... or Rerun Setup."),
		"setupStepPendingTitle":                  tblOr(table, "app.setup.step.pending", "Pending"),
		"setupStepRunningTitle":                  tblOr(table, "app.setup.step.running", "Running"),
		"setupStepOkTitle":                       tblOr(table, "app.setup.step.ok", "OK"),
		"setupStepWarningTitle":                  tblOr(table, "app.setup.step.warning", "Warning"),
		"setupStepFailedTitle":                   tblOr(table, "app.setup.step.failed", "Failed"),
		"setupStepUnavailableTitle":              tblOr(table, "app.setup.step.unavailable", "Unavailable"),
		"setupStepUpdateAvailableTitle":          tblOr(table, "app.setup.step.updateAvailable", "Update available"),
		"setupStepUpdateCheckOffTitle":           tblOr(table, "app.setup.step.updateCheckOff", "Off"),
		"setupStepAppUpdateTitle":                tblOr(table, "app.setup.step.appUpdate", "Check for app updates"),
		"setupStepKindAppUpdateLabel":            tblOr(table, "app.setup.step.kind.appUpdate", "App updater"),
		"setupStepKindScriptLabel":               tblOr(table, "app.setup.step.kind.script", "Script"),
		"setupStepKindPathToolLabel":             tblOr(table, "app.setup.step.kind.pathTool", "Tool on PATH"),
		"setupStepKindHomebrewPackageLabel":      tblOr(table, "app.setup.step.kind.homebrewPackage", "Homebrew package"),
		"setupStepKindPixiInstallLabel":          tblOr(table, "app.setup.step.kind.pixiInstall", "Pixi install"),
		"setupStepKindPixiRunLabel":              tblOr(table, "app.setup.step.kind.pixiRun", "Pixi command"),
		"chooseButtonTitle":                      tblOr(table, "app.pathPicker.chooseButton.title", "Choose..."),
		"pathPickerErrorTitle":                   tblOr(table, "app.pathPicker.error.title", "Could not choose path"),
		"settingsFileLabel":                      tblOr(table, "app.settingsFile.label", "Settings File"),
		"loadButtonTitle":                        tblOr(table, "app.loadButton.title", "Load"),
		"saveButtonTitle":                        tblOr(table, "app.saveButton.title", "Save"),
		"actionsColumnTitle":                     tblOr(table, "app.actionsColumn.title", "Actions"),
		"loadingTitle":                           tblOr(table, "app.loading.title", "Loading..."),
		"refreshingTitle":                        tblOr(table, "app.refreshing.title", "Refreshing..."),
		"retryButtonTitle":                       tblOr(table, "app.retryButton.title", "Retry"),
		"dataSourceCommandUnavailableTitle":      tblOr(table, "app.dataSource.commandUnavailable.title", "A command needed to load this data is unavailable."),
		"dataSourceDetailsTitle":                 tblOr(table, "app.dataSource.details.title", "Details"),
		"dataSourceLoadFailedTitle":              tblOr(table, "app.dataSource.loadFailed.title", "Could not load this data."),
		"dataSourceRuntimeMissingTitle":          tblOr(table, "app.dataSource.runtimeMissing.title", "The WGS Extract runtime isn’t installed."),
		"dataSourceSetupRequiredTitle":           tblOr(table, "app.dataSource.setupRequired.title", "Finish setting up WGS Extract to use this page"),
		"sectionExpandLabel":                     tblOr(table, "app.section.expand.label", "Expand Section"),
		"sectionExpandAllLabel":                  tblOr(table, "app.section.expandAll.label", "Expand all"),
		"sectionCollapseLabel":                   tblOr(table, "app.section.collapse.label", "Collapse Section"),
		"loadWebUITitle":                         tblOr(table, "app.error.loadWebUI.title", "Could not load Web UI"),
		"libraryEmptyTitle":                      tblOr(table, "app.library.empty", "No library items are defined."),
		"libraryFilterLabel":                     tblOr(table, "app.library.filter.label", "Filter by keyword"),
		"librarySelectAllLabel":                  tblOr(table, "app.library.selectAll.label", "Check all the rows shown"),
		"librarySortColumnTooltip":               tblOr(table, "app.library.sort.columnTooltip", "Sort by this column. Click again to reverse the order."),
		"librarySortDefaultTitle":                tblOr(table, "app.library.sort.default.title", "Default Sort"),
		"librarySortDefaultTooltip":              tblOr(table, "app.library.sort.default.tooltip", "Clear the column sort and show the rows in their original order."),
		"libraryNoMatchesTitle":                  tblOr(table, "app.library.noMatches", "No items match the filter."),
		"actionEstimateLabelFormat":              tblOr(table, "app.action.estimate.labelFormat", "Estimated time: about %{duration}"),
		"actionMissingInputsFormat":              tblOr(table, "app.action.missingInputs.format", "Missing: %{inputs}"),
		"actionUnavailableTitle":                 tblOr(table, "app.action.unavailable.title", "This action is not available."),
		"terminalCloseTabLabelFormat":            tblOr(table, "app.terminal.closeTab.labelFormat", "Close log for %{title}"),
		"terminalExitCodeTitleFormat":            tblOr(table, "app.terminal.exitCode.titleFormat", "Exit code %{code}"),
		"terminalExitDetailFormat":               tblOr(table, "app.terminal.exitCode.detailFormat", "%{command} exited with code %{code}."),
		"terminalNonzeroExitSummary":             tblOr(table, "app.terminal.nonzeroExit.summary", "The command exited with a non-zero status. Check the command output for details."),
		"terminalProcessErrorTitle":              tblOr(table, "app.terminal.processError.title", "Command failed"),
		"terminalJobSubmissionUnknown":           tblOr(table, "app.terminal.jobSubmissionUnknown", "The server may still be running this job. Check its status before trying again."),
		"terminalProcessErrorSummary":            tblOr(table, "app.terminal.processError.summary", "The command could not complete."),
		"configLoadedFormat":                     tblOr(table, "app.config.loaded.format", "Loaded settings from %{path}"),
		"configLoadErrorFormat":                  tblOr(table, "app.config.loadError.format", "Could not load %{label}: %{error}"),
		"configSavedFormat":                      tblOr(table, "app.config.saved.format", "Saved %{count} setting(s) to %{path}"),
		"configSaveErrorFormat":                  tblOr(table, "app.config.saveError.format", "Could not save %{label}: %{error}"),
		"actionPrecheckDiskSpaceTitle":           tblOr(table, "app.action.precheck.diskSpace.title", "Not enough free disk space"),
		"actionPrecheckDiskSpaceMessageFormat":   tblOr(table, "app.action.precheck.diskSpace.messageFormat", "Need %{required} GB free at %{path}, only %{available} GB available."),
		"actionPrecheckDiskSpaceInfoTitle":       tblOr(table, "app.action.precheck.diskSpace.infoTitle", "Disk space estimate"),
		"actionPrecheckDiskSpaceInfoFormat":      tblOr(table, "app.action.precheck.diskSpace.infoFormat", "Estimated %{required} GB needed at %{path} (%{available} GB free)."),
		"resultTitle":                            tblOr(table, "app.result.title", "Result"),
		"resultStatusOkTitle":                    tblOr(table, "app.result.status.ok", "Completed"),
		"resultStatusFailedTitle":                tblOr(table, "app.result.status.failed", "Failed"),
		"resultStatusCancelledTitle":             tblOr(table, "app.result.status.cancelled", "Cancelled"),
		"resultWarningsTitle":                    tblOr(table, "app.result.warnings.title", "Warnings"),
		"resultMetricsTitle":                     tblOr(table, "app.result.metrics.title", "Key metrics"),
		"resultOutputsTitle":                     tblOr(table, "app.result.outputs.title", "Output files"),
		"resultOpenTitle":                        tblOr(table, "app.result.open.title", "Open"),
		"resultRevealTitle":                      tblOr(table, "app.result.reveal.title", "Show in Folder"),
		"resultManifestLabel":                    tblOr(table, "app.result.manifest.label", "Result manifest"),
		"resultDocumentTitle":                    tblOr(table, "app.result.document.title", "Full result (JSON)"),
		"resultUsageTitle":                       tblOr(table, "app.result.usage.title", "Check the selected options"),
		"resultTroubleshootingTitle":             tblOr(table, "app.result.troubleshooting.title", "Troubleshooting guide"),
		"resultTroubleshootingOpenError":         tblOr(table, "app.result.troubleshooting.openError", "Could not open the troubleshooting guide"),
		"resultMissingDependencyTitle":           tblOr(table, "app.result.missingDependency.title", "A required tool is not installed"),
		"resultOpenSetupTitle":                   tblOr(table, "app.result.openSetup.title", "Open Setup"),
		"resultCardTitle":                        tblOr(table, "app.result.card.title", "Result card"),
		"resultCardSourceFormat":                 tblOr(table, "app.result.card.sourceFormat", "Shown from %{file}"),
		"resultCardViewTitle":                    tblOr(table, "app.result.card.view.title", "View Card"),
		"resultCardCloseTitle":                   tblOr(table, "app.result.card.close.title", "Close"),
		"resultCardRerunTitle":                   tblOr(table, "app.result.card.rerun.title", "Force Run Again"),
		"alreadyRunTitle":                        tblOr(table, "app.alreadyRun.title", "Command already run"),
		"alreadyRunMessage":                      tblOr(table, "app.alreadyRun.message", "This command has already been run and its output files are newer than the input:"),
		"alreadyRunQuestion":                     tblOr(table, "app.alreadyRun.question", "Would you like to force run it again?"),
		"alreadyRunForceButtonTitle":             tblOr(table, "app.alreadyRun.force", "Force Run Again"),
		"alreadyRunCancelButtonTitle":            tblOr(table, "app.alreadyRun.cancel", "Cancel"),
		"alreadyRunMoreFilesFormat":              tblOr(table, "app.alreadyRun.moreFiles", "and %{count} more"),
		"prerequisitesTitle":                     tblOr(table, "app.prerequisites.title", "Something this command needs is missing"),
		"prerequisitesMessage":                   tblOr(table, "app.prerequisites.message", "This command needs data or tools that aren't installed yet:"),
		"prerequisitesStillMissingMessage":       tblOr(table, "app.prerequisites.stillMissing", "It still isn't installed. Install it, or install it yourself and click Continue again."),
		"prerequisitesManualNote":                tblOr(table, "app.prerequisites.manualNote", "To install it yourself, use the library or Tools pages, then click Continue."),
		"prerequisitesInstallButtonTitle":        tblOr(table, "app.prerequisites.install", "Install and Continue"),
		"prerequisitesContinueButtonTitle":       tblOr(table, "app.prerequisites.continue", "Continue"),
		"prerequisitesCancelButtonTitle":         tblOr(table, "app.prerequisites.cancel", "Cancel"),
		"prerequisitesCheckingTitle":             tblOr(table, "app.prerequisites.checking", "Checking for required data and tools…"),
		"prerequisitesInstallTitleFormat":        tblOr(table, "app.prerequisites.installTitleFormat", "Install %{name}"),
		"libraryStatusLabels": map[string]string{
			"installed":        tblOr(table, "library.status.installed", "installed"),
			"unindexed":        tblOr(table, "library.status.unindexed", "unindexed"),
			"incomplete":       tblOr(table, "library.status.incomplete", "incomplete"),
			"missing":          tblOr(table, "library.status.missing", "missing"),
			"unavailable":      tblOr(table, "library.status.unavailable", "not available"),
			"update-available": tblOr(table, "library.status.updateAvailable", "update available"),
		},
		"libraryTagLabels": tagLabels,
	}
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
			localizeStringField(pm, table, "title", "summary", "headerTitle", "sidebarGroup")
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
				localizeStringField(om, table, "title", "tooltip", "group", "category", "groupTooltip", "categoryTooltip", "disabledTooltip")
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
		localizeStringField(hr, table, "label")
	}
	if settings, ok := cm["settings"].([]any); ok {
		for _, st := range settings {
			if stm, ok := st.(map[string]any); ok && stm != nil {
				localizeStringField(stm, table, "label", "placeholder", "tooltip")
				if opts, ok := stm["options"].([]any); ok {
					for _, o := range opts {
						if om, ok := o.(map[string]any); ok && om != nil {
							localizeStringField(om, table, "title", "tooltip", "group", "category", "groupTooltip", "categoryTooltip", "disabledTooltip")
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
					if ctrl.Kind == "configEditor" && ctrl.ConfigFile != nil && ctrl.ConfigFile.Path != "" {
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
									key := setting.Key
									if key == "" {
										key = setting.ID
									}
									if val, exists := doc[key]; exists {
										configValues[key] = val
									} else if setting.Value != nil {
										configValues[key] = setting.Value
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
