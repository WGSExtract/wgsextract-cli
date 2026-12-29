package runner

import (
	"archive/tar"
	"archive/zip"
	"compress/gzip"
	"context"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"unicode/utf8"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const chooseBundleMessage = "Choose a bundle folder, manifest.json file, or bundle archive (.zip, .tar, .tar.gz, .tgz)."

const (
	maxBundleArchiveEntries    = 10000
	maxBundleArchiveTotalBytes = 256 << 20 // 256 MiB
)

var (
	validResultDocumentFormats = map[string]struct{}{
		"wgsextract.result/1": {},
	}
	validSetupStepKinds = map[string]struct{}{
		"setupScript": {},
		"script":      {},
		"pathTool":    {},
		"command":     {},
		"pixi":        {},
		"conda":       {},
	}
	scriptSetupStepKindSet = map[string]struct{}{
		"setupScript": {},
		"script":      {},
	}
	validSetupPlatforms = map[string]string{
		"macos":   "macos",
		"darwin":  "macos",
		"linux":   "linux",
		"windows": "windows",
		"win32":   "windows",
		"posix":   "posix",
	}
	validConfigFilePrefixes = []string{
		"{{bundleRoot}}/",
		"{{bundleWorkspace}}/",
		"{{usersWorkspace}}/",
		"{{home}}/",
		"{{configHome}}/",
		"{{userConfig}}/",
		"{{applicationSupport}}/",
		"{{appConfig}}/",
		"{{appData}}/",
		"~/",
	}
	driveLetterRe        = regexp.MustCompile(`^[A-Za-z]:`)
	serverOperationRe    = regexp.MustCompile(`^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$`)
	platformFolderSet    = map[string]struct{}{"windows": {}, "posix": {}, "macos": {}, "linux": {}}
	scriptExtensionStems = map[string]struct{}{".sh": {}, ".ps1": {}, ".cmd": {}, ".bat": {}, ".py": {}}
)

// ResolveBundleSourceRoot resolves a bundle directory, manifest.json file, or bundle archive
// (.zip, .tar, .tar.gz, .tgz) into a directory containing manifest.json.
// Call cleanup() when done (no-op for non-archives).
func ResolveBundleSourceRoot(source string) (root string, cleanup func(), err error) {
	noop := func() {}
	value := strings.TrimSpace(source)
	if value == "" {
		return "", noop, errors.New(chooseBundleMessage)
	}
	resolved, err := filepath.Abs(value)
	if err != nil {
		return "", noop, errors.New(chooseBundleMessage)
	}
	info, err := os.Stat(resolved)
	if err != nil {
		return "", noop, errors.New(chooseBundleMessage)
	}
	if info.IsDir() {
		return resolved, noop, nil
	}
	if info.Mode().IsRegular() && strings.EqualFold(filepath.Base(resolved), "manifest.json") {
		return filepath.Dir(resolved), noop, nil
	}
	if info.Mode().IsRegular() {
		format := bundleArchiveFormat(resolved)
		if format != "" {
			return extractBundleArchive(resolved, format)
		}
	}
	return "", noop, errors.New(chooseBundleMessage)
}

func bundleArchiveFormat(filePath string) string {
	lower := strings.ToLower(filePath)
	switch {
	case strings.HasSuffix(lower, ".tar.gz"), strings.HasSuffix(lower, ".tgz"):
		return "tar.gz"
	case strings.HasSuffix(lower, ".tar"):
		return "tar"
	case strings.HasSuffix(lower, ".zip"):
		return "zip"
	default:
		return ""
	}
}

func extractBundleArchive(archivePath, format string) (string, func(), error) {
	tmpDir, err := os.MkdirTemp("", "wgsextract-bundle-archive-*")
	if err != nil {
		return "", func() {}, err
	}
	cleanup := func() { _ = os.RemoveAll(tmpDir) }

	var extractErr error
	switch format {
	case "zip":
		extractErr = extractZipArchive(archivePath, tmpDir)
	case "tar", "tar.gz":
		extractErr = extractTarArchive(archivePath, tmpDir, format == "tar.gz")
	default:
		extractErr = errors.New(chooseBundleMessage)
	}
	if extractErr != nil {
		cleanup()
		return "", func() {}, extractErr
	}

	root, err := findExtractedBundleRoot(tmpDir)
	if err != nil {
		cleanup()
		return "", func() {}, err
	}
	return root, cleanup, nil
}

func safeArchiveTarget(destDir, rawName string) (string, error) {
	cleaned := strings.ReplaceAll(rawName, "\\", "/")
	if cleaned == "" || strings.HasPrefix(cleaned, "/") || driveLetterRe.MatchString(cleaned) {
		return "", fmt.Errorf("unsafe archive entry path: %s", rawName)
	}
	rel := filepath.Clean(filepath.FromSlash(cleaned))
	if rel == "." {
		return destDir, nil
	}
	if rel == ".." || strings.HasPrefix(rel, ".."+string(os.PathSeparator)) || filepath.IsAbs(rel) {
		return "", fmt.Errorf("archive entry escapes destination: %s", rawName)
	}
	target := filepath.Join(destDir, rel)
	if target != destDir && !strings.HasPrefix(target, destDir+string(os.PathSeparator)) {
		return "", fmt.Errorf("archive entry escapes destination: %s", rawName)
	}
	return target, nil
}

func extractZipArchive(archivePath, destDir string) error {
	zr, err := zip.OpenReader(archivePath)
	if err != nil {
		return fmt.Errorf("open zip archive: %w", err)
	}
	defer zr.Close()

	if len(zr.File) > maxBundleArchiveEntries {
		return errors.New("bundle archive has too many entries")
	}
	var totalWritten int64
	for _, f := range zr.File {
		if f.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("bundle archive may not contain symlinks: %s", f.Name)
		}
		target, err := safeArchiveTarget(destDir, f.Name)
		if err != nil {
			return err
		}
		if f.FileInfo().IsDir() {
			if err := os.MkdirAll(target, 0o755); err != nil {
				return err
			}
			continue
		}
		if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
			return err
		}
		rc, err := f.Open()
		if err != nil {
			return err
		}
		remaining := maxBundleArchiveTotalBytes - totalWritten
		if remaining < 0 {
			_ = rc.Close()
			return errors.New("bundle archive exceeds maximum uncompressed size")
		}
		out, err := os.OpenFile(target, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o644)
		if err != nil {
			_ = rc.Close()
			return err
		}
		n, copyErr := io.Copy(out, io.LimitReader(rc, remaining+1))
		closeErr := out.Close()
		_ = rc.Close()
		if copyErr != nil {
			return copyErr
		}
		if closeErr != nil {
			return closeErr
		}
		totalWritten += n
		if totalWritten > maxBundleArchiveTotalBytes {
			return errors.New("bundle archive exceeds maximum uncompressed size")
		}
	}
	return nil
}

func extractTarArchive(archivePath, destDir string, gzipped bool) error {
	f, err := os.Open(archivePath)
	if err != nil {
		return err
	}
	defer f.Close()

	var reader io.Reader = f
	if gzipped {
		gz, err := gzip.NewReader(f)
		if err != nil {
			return fmt.Errorf("open gzip archive: %w", err)
		}
		defer gz.Close()
		reader = gz
	}

	tr := tar.NewReader(reader)
	entries := 0
	var totalWritten int64
	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return fmt.Errorf("read tar archive: %w", err)
		}
		entries++
		if entries > maxBundleArchiveEntries {
			return errors.New("bundle archive has too many entries")
		}
		if hdr.Typeflag == tar.TypeSymlink || hdr.Typeflag == tar.TypeLink {
			return fmt.Errorf("bundle archive may not contain links: %s", hdr.Name)
		}
		target, err := safeArchiveTarget(destDir, hdr.Name)
		if err != nil {
			return err
		}
		switch hdr.Typeflag {
		case tar.TypeDir:
			if err := os.MkdirAll(target, 0o755); err != nil {
				return err
			}
		case tar.TypeReg:
			if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
				return err
			}
			remaining := maxBundleArchiveTotalBytes - totalWritten
			if remaining < 0 {
				return errors.New("bundle archive exceeds maximum uncompressed size")
			}
			out, err := os.OpenFile(target, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o644)
			if err != nil {
				return err
			}
			n, copyErr := io.Copy(out, io.LimitReader(tr, remaining+1))
			closeErr := out.Close()
			if copyErr != nil {
				return copyErr
			}
			if closeErr != nil {
				return closeErr
			}
			totalWritten += n
			if totalWritten > maxBundleArchiveTotalBytes {
				return errors.New("bundle archive exceeds maximum uncompressed size")
			}
		}
	}
	return nil
}

func findExtractedBundleRoot(extractDir string) (string, error) {
	if _, err := os.Stat(filepath.Join(extractDir, "manifest.json")); err == nil {
		return extractDir, nil
	}
	entries, err := os.ReadDir(extractDir)
	if err != nil {
		return "", err
	}
	var dirs []string
	for _, e := range entries {
		if e.IsDir() && !strings.HasPrefix(e.Name(), ".") && e.Name() != "__MACOSX" {
			dirs = append(dirs, filepath.Join(extractDir, e.Name()))
		}
	}
	if len(dirs) == 1 {
		if _, err := os.Stat(filepath.Join(dirs[0], "manifest.json")); err == nil {
			return dirs[0], nil
		}
	}
	return "", errors.New("bundle archive does not contain manifest.json")
}

// ValidateBundle loads and validates a bundle directory, manifest.json, or archive
// (manifest schema + toolVersionFile + platform script sets).
func ValidateBundle(ctx context.Context, source string) (*BundleManifest, error) {
	root, cleanup, err := ResolveBundleSourceRoot(source)
	if err != nil {
		return nil, err
	}
	defer cleanup()

	manifest, err := LoadManifestFromRootWithOptions(ctx, root, nil)
	if err != nil {
		return nil, manifestFolderDiagnostic(root, err)
	}
	if err := ValidateManifestSchema(manifest); err != nil {
		return nil, err
	}
	if err := validateSetupToolVersionFiles(ctx, manifest, root); err != nil {
		return nil, err
	}
	if err := ValidatePlatformScriptSets(root, manifest); err != nil {
		return nil, err
	}
	return manifest, nil
}

// ValidateManifestSchema checks a loaded manifest against the Classic bundle schema rules.
func ValidateManifestSchema(manifest *BundleManifest) error {
	if manifest == nil || manifest.Raw == nil {
		return errors.New("bundle manifest is empty")
	}
	raw := manifest.Raw
	if err := requireNonEmptyField(raw["id"], "id"); err != nil {
		return err
	}
	if v, ok := raw["version"]; ok && v != nil {
		if err := requireNonEmptyField(v, "version"); err != nil {
			return err
		}
	}
	if err := requireNonEmptyField(raw["displayName"], "displayName"); err != nil {
		return err
	}
	if err := requireNonEmptyField(raw["summary"], "summary"); err != nil {
		return err
	}
	if v, ok := raw["iconPath"]; ok && v != nil {
		if err := validateRelPath(v, "iconPath"); err != nil {
			return err
		}
	}
	if err := validateTextIconField(raw["textIcon"], "textIcon"); err != nil {
		return err
	}

	rawPages, ok := raw["pages"].([]any)
	if !ok || len(rawPages) == 0 {
		return errors.New("Bundle manifest must define at least one page.")
	}
	if err := validateUniqueObjectIDs(rawPages, "pages"); err != nil {
		return err
	}
	if len(manifest.PageFiles) > 0 {
		if err := validateUniqueStrings(manifest.PageFiles, "pages"); err != nil {
			return err
		}
	}

	if err := validateExitCodeReferenceRaw(raw["exitCodeReference"]); err != nil {
		return err
	}
	if err := validateJobServerRaw(raw["jobServer"]); err != nil {
		return err
	}
	if err := validateResultDocumentRaw(raw["resultDocument"]); err != nil {
		return err
	}
	if err := validatePrerequisitesRaw(raw["prerequisites"]); err != nil {
		return err
	}
	pageIDs := make(map[string]struct{}, len(rawPages))
	for _, rp := range rawPages {
		if pm, ok := rp.(map[string]any); ok {
			if id, ok := pm["id"].(string); ok {
				pageIDs[id] = struct{}{}
			}
		}
	}
	if err := validateSelectionRaw(raw["selection"], pageIDs); err != nil {
		return err
	}
	if setupMap, ok := raw["setup"].(map[string]any); ok {
		if steps, ok := setupMap["steps"].([]any); ok {
			if err := validateSetupStepsRaw(steps, "setup.steps"); err != nil {
				return err
			}
		}
	}
	if uninstallMap, ok := raw["uninstall"].(map[string]any); ok {
		if steps, ok := uninstallMap["steps"].([]any); ok {
			if err := validateSetupStepsRaw(steps, "uninstall.steps"); err != nil {
				return err
			}
		}
	}

	for _, rp := range rawPages {
		pm, ok := rp.(map[string]any)
		if !ok {
			return errors.New("Bundle manifest page must be an object.")
		}
		if err := validatePageRaw(pm, pageIDs); err != nil {
			return err
		}
	}
	return nil
}

func requireNonEmptyField(v any, fieldPath string) error {
	s, ok := v.(string)
	if !ok || strings.TrimSpace(s) == "" {
		return fmt.Errorf("Required field is empty: %s", fieldPath)
	}
	return nil
}

func validateUniqueStrings(values []string, fieldPath string) error {
	seen := make(map[string]struct{}, len(values))
	for _, v := range values {
		if _, dup := seen[v]; dup {
			return fmt.Errorf("Duplicate id '%s' at %s.", v, fieldPath)
		}
		seen[v] = struct{}{}
	}
	return nil
}

func validateUniqueObjectIDs(items []any, fieldPath string) error {
	ids := make([]string, 0, len(items))
	for _, item := range items {
		m, ok := item.(map[string]any)
		if !ok {
			continue
		}
		if id, ok := m["id"]; ok && id != nil {
			ids = append(ids, fmt.Sprint(id))
		}
	}
	return validateUniqueStrings(ids, fieldPath)
}

func validateRelPath(v any, fieldPath string) error {
	raw := strings.TrimSpace(fmt.Sprint(v))
	if v == nil {
		raw = ""
	}
	norm := strings.ReplaceAll(raw, "\\", "/")
	if strings.HasPrefix(norm, "/") || driveLetterRe.MatchString(norm) || strings.Contains(norm, "..") {
		return fmt.Errorf("Invalid relative path at %s: %v", fieldPath, v)
	}
	return nil
}

func validateBundledScriptRelPath(v any, fieldPath string) error {
	if err := validateRelPath(v, fieldPath); err != nil {
		return err
	}
	trimmed := strings.TrimSpace(fmt.Sprint(v))
	if strings.HasPrefix(trimmed, "~") || strings.Contains(trimmed, "{{") || strings.Contains(trimmed, "}}") {
		return fmt.Errorf("Invalid relative path at %s: %v", fieldPath, v)
	}
	return nil
}

func validateConfigFilePathField(v any, fieldPath string) error {
	trimmed := strings.TrimSpace(fmt.Sprint(v))
	if v == nil {
		trimmed = ""
	}
	hasAllowed := false
	for _, p := range validConfigFilePrefixes {
		if strings.HasPrefix(trimmed, p) {
			hasAllowed = true
			break
		}
	}
	if strings.HasPrefix(trimmed, "/") || strings.Contains(trimmed, "..") || (strings.HasPrefix(trimmed, "{{") && !hasAllowed) {
		return fmt.Errorf("Invalid relative path at %s: %v", fieldPath, v)
	}
	return nil
}

func validateTextIconField(v any, fieldPath string) error {
	if v == nil {
		return nil
	}
	if err := requireNonEmptyField(v, fieldPath); err != nil {
		return err
	}
	s := v.(string)
	// Count visual characters conservatively (allow emoji sequences with ZWJ/variation selectors).
	if utf8.RuneCountInString(s) > 4 && !strings.ContainsRune(s, '\u200d') && !strings.ContainsRune(s, '\ufe0f') {
		return fmt.Errorf("Text icon at %s must be 1 or 2 characters: %s", fieldPath, s)
	}
	return nil
}

func isRawStringSlice(v any) bool {
	arr, ok := v.([]any)
	if !ok {
		return false
	}
	for _, item := range arr {
		if _, ok := item.(string); !ok {
			return false
		}
	}
	return true
}

func validateExitCodeReferenceRaw(v any) error {
	if v == nil {
		return nil
	}
	arr, ok := v.([]any)
	if !ok {
		return errors.New("Invalid exitCodeReference: expected an array.")
	}
	codes := make([]string, 0, len(arr))
	for _, raw := range arr {
		m, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		code := fmt.Sprint(m["code"])
		codes = append(codes, code)
		if err := requireNonEmptyField(m["title"], fmt.Sprintf("exitCodeReference.%s.title", code)); err != nil {
			return err
		}
		if err := requireNonEmptyField(m["summary"], fmt.Sprintf("exitCodeReference.%s.summary", code)); err != nil {
			return err
		}
	}
	return validateUniqueStrings(codes, "exitCodeReference")
}

func validateSelectionRaw(v any, pageIDs map[string]struct{}) error {
	if v == nil {
		return nil
	}
	m, ok := v.(map[string]any)
	if !ok {
		return errors.New("Invalid selection: expected an object.")
	}
	if err := requireNonEmptyField(m["field"], "selection.field"); err != nil {
		return err
	}
	if pageVal, ok := m["page"]; ok && pageVal != nil {
		ps, ok := pageVal.(string)
		if !ok {
			return fmt.Errorf("Invalid selection.page: no page '%v'.", pageVal)
		}
		if _, exists := pageIDs[ps]; !exists {
			return fmt.Errorf("Invalid selection.page: no page '%s'.", ps)
		}
	}
	if cf, ok := m["clearFields"]; ok && cf != nil {
		arr, ok := cf.([]any)
		if !ok {
			return errors.New("Invalid selection.clearFields: expected an array of field ids.")
		}
		for _, item := range arr {
			s, ok := item.(string)
			if !ok || strings.TrimSpace(s) == "" {
				return errors.New("Invalid selection.clearFields: expected an array of field ids.")
			}
		}
	}
	return nil
}

func validateJobServerRaw(v any) error {
	if v == nil {
		return nil
	}
	m, ok := v.(map[string]any)
	if !ok {
		return errors.New("Invalid jobServer: expected an object.")
	}
	cmd, _ := m["command"].(map[string]any)
	if err := requireNonEmptyField(cmd["executable"], "jobServer.command.executable"); err != nil {
		return err
	}
	if t, ok := m["startupTimeoutSeconds"]; ok && t != nil {
		f, ok := t.(float64)
		if !ok || math.IsNaN(f) || math.IsInf(f, 0) || f <= 0 || f*1e9 < 1 || f*1e9 >= float64(math.MaxInt64) {
			return errors.New("Invalid jobServer.startupTimeoutSeconds: expected a positive number.")
		}
	}
	return nil
}

func validateResultDocumentRaw(v any) error {
	if v == nil {
		return nil
	}
	m, ok := v.(map[string]any)
	if !ok {
		return errors.New("Invalid resultDocument: expected an object.")
	}
	format, _ := m["format"].(string)
	if _, ok := validResultDocumentFormats[format]; !ok {
		return errors.New("Invalid resultDocument.format: expected one of wgsextract.result/1.")
	}
	exes, ok := m["executables"].([]any)
	if !ok || len(exes) == 0 {
		return errors.New("Invalid resultDocument.executables: expected at least one executable.")
	}
	for i, exe := range exes {
		if err := requireNonEmptyField(exe, fmt.Sprintf("resultDocument.executables.%d", i)); err != nil {
			return err
		}
	}
	if args, ok := m["arguments"]; ok && args != nil && !isRawStringSlice(args) {
		return errors.New("Invalid resultDocument.arguments: expected an array of strings.")
	}
	if args, ok := m["cardArguments"]; ok && args != nil && !isRawStringSlice(args) {
		return errors.New("Invalid resultDocument.cardArguments: expected an array of strings.")
	}
	return nil
}

func validatePrerequisitesRaw(v any) error {
	if v == nil {
		return nil
	}
	m, ok := v.(map[string]any)
	if !ok {
		return errors.New("Invalid prerequisites: expected an object.")
	}
	cmd, _ := m["command"].(map[string]any)
	if err := requireNonEmptyField(cmd["executable"], "prerequisites.command.executable"); err != nil {
		return err
	}
	if args, ok := cmd["arguments"]; ok && args != nil && !isRawStringSlice(args) {
		return errors.New("Invalid prerequisites.command.arguments: expected an array of strings.")
	}
	exes, ok := m["executables"].(map[string]any)
	if !ok || len(exes) == 0 {
		return errors.New("Invalid prerequisites.executables: expected an object naming at least one executable.")
	}
	for k, prefix := range exes {
		if !isRawStringSlice(prefix) {
			return fmt.Errorf("Invalid prerequisites.executables.%s: expected an array of strings.", k)
		}
	}
	if labels, ok := m["kindLabels"].(map[string]any); ok {
		for k, label := range labels {
			if err := requireNonEmptyField(label, fmt.Sprintf("prerequisites.kindLabels.%s", k)); err != nil {
				return err
			}
		}
	}
	return nil
}

func validateSetupStepsRaw(steps []any, scope string) error {
	if err := validateUniqueObjectIDs(steps, scope); err != nil {
		return err
	}
	for idx, raw := range steps {
		step, ok := raw.(map[string]any)
		if !ok {
			return fmt.Errorf("Invalid %s.%d: expected an object.", scope, idx)
		}
		id := fmt.Sprint(step["id"])
		base := fmt.Sprintf("%s.%s", scope, id)
		indexed := fmt.Sprintf("%s.%d", scope, idx)
		if err := requireNonEmptyField(step["id"], base+".id"); err != nil {
			return err
		}
		if err := requireNonEmptyField(step["label"], base+".label"); err != nil {
			return err
		}
		if err := requireNonEmptyField(step["value"], base+".value"); err != nil {
			return err
		}
		kind, _ := step["kind"].(string)
		if _, ok := validSetupStepKinds[kind]; !ok {
			return fmt.Errorf("Invalid %s.kind: unsupported setup step kind %q.", base, kind)
		}
		if _, isScript := scriptSetupStepKindSet[kind]; isScript {
			if err := validateRelPath(step["value"], base+".value"); err != nil {
				return err
			}
		}
		if wd, ok := step["workingDirectory"]; ok && wd != nil {
			if err := validateRelPath(wd, base+".workingDirectory"); err != nil {
				return err
			}
		}
		for _, k := range []string{"toolName", "toolVersion", "installedVersionFile", "legacyPixiVersionFile"} {
			if val, ok := step[k]; ok && val != nil {
				if err := requireNonEmptyField(val, base+"."+k); err != nil {
					return err
				}
			}
		}
		if tvf, ok := step["toolVersionFile"]; ok && tvf != nil {
			if err := validateRelPath(tvf, base+".toolVersionFile"); err != nil {
				return err
			}
		}
		if ivf, _ := step["installedVersionFile"].(string); ivf != "" {
			tv, _ := step["toolVersion"].(string)
			tvf, _ := step["toolVersionFile"].(string)
			if tv == "" && tvf == "" {
				return fmt.Errorf("Invalid %s.installedVersionFile: requires an expected tool version.", base)
			}
		}
		if ra, ok := step["requiresAdmin"]; ok && ra != nil {
			if _, ok := ra.(bool); !ok {
				return fmt.Errorf("Invalid %s.requiresAdmin: expected a boolean.", indexed)
			}
		}
		if plats, ok := step["platforms"]; ok && plats != nil {
			arr, ok := plats.([]any)
			if !ok {
				return fmt.Errorf("Invalid %s.platforms: expected an array.", indexed)
			}
			for pi, p := range arr {
				ps := strings.ToLower(strings.TrimSpace(fmt.Sprint(p)))
				if _, valid := validSetupPlatforms[ps]; !valid {
					return fmt.Errorf("Unsupported setup platform at %s.platforms.%d: %v", indexed, pi, p)
				}
			}
		}
	}
	return nil
}

func validateConditionsRaw(v any, fieldPath string) error {
	if v == nil {
		return nil
	}
	arr, ok := v.([]any)
	if !ok {
		return fmt.Errorf("Invalid %s: expected an array.", fieldPath)
	}
	for i, raw := range arr {
		c, ok := raw.(map[string]any)
		if !ok {
			return fmt.Errorf("Invalid %s.%d: expected an object.", fieldPath, i)
		}
		cp := fmt.Sprintf("%s.%d", fieldPath, i)
		if err := requireNonEmptyField(c["placeholder"], cp+".placeholder"); err != nil {
			return err
		}
		hasTest := false
		for _, k := range []string{"equals", "notEquals", "exists", "lessThan", "lessThanOrEqual", "greaterThan", "greaterThanOrEqual"} {
			if val, exists := c[k]; exists && val != nil {
				hasTest = true
				break
			}
		}
		if !hasTest {
			for _, k := range []string{"in", "notIn"} {
				if list, ok := c[k].([]any); ok && len(list) > 0 {
					hasTest = true
					break
				}
			}
		}
		if !hasTest {
			return fmt.Errorf("Required field is empty: %s", cp)
		}
	}
	return nil
}

func validateConfirmationRaw(v any, fieldPath string) error {
	if v == nil {
		return nil
	}
	m, ok := v.(map[string]any)
	if !ok {
		return fmt.Errorf("Invalid %s: expected an object.", fieldPath)
	}
	if err := requireNonEmptyField(m["title"], fieldPath+".title"); err != nil {
		return err
	}
	if err := requireNonEmptyField(m["confirmButtonTitle"], fieldPath+".confirmButtonTitle"); err != nil {
		return err
	}
	if err := requireNonEmptyField(m["cancelButtonTitle"], fieldPath+".cancelButtonTitle"); err != nil {
		return err
	}
	for _, k := range []string{"requiredText", "prompt"} {
		if val, ok := m[k]; ok && val != nil {
			if err := requireNonEmptyField(val, fieldPath+"."+k); err != nil {
				return err
			}
		}
	}
	return nil
}

func validateDataSourceRaw(v any, fieldPath string) error {
	m, ok := v.(map[string]any)
	if !ok {
		return fmt.Errorf("Invalid %s: expected an object.", fieldPath)
	}
	if err := requireNonEmptyField(m["path"], fieldPath+".path"); err != nil {
		return err
	}
	if err := validateBundledScriptRelPath(m["path"], fieldPath+".path"); err != nil {
		return err
	}
	if wd, ok := m["workingDirectory"]; ok && wd != nil {
		if err := validateBundledScriptRelPath(wd, fieldPath+".workingDirectory"); err != nil {
			return err
		}
	}
	if ts, ok := m["timeoutSeconds"]; ok && ts != nil {
		f, ok := ts.(float64)
		if !ok || math.IsNaN(f) || math.IsInf(f, 0) || f <= 0 || f*1e9 < 1 || f*1e9 >= float64(math.MaxInt64) {
			return fmt.Errorf("%s.timeoutSeconds must be a positive number.", fieldPath)
		}
	}
	if tr, ok := m["transform"]; ok && tr != nil {
		tm, ok := tr.(map[string]any)
		if !ok {
			return fmt.Errorf("Invalid %s.transform: expected an object.", fieldPath)
		}
		if err := requireNonEmptyField(tm["module"], fieldPath+".transform.module"); err != nil {
			return err
		}
		if err := validateBundledScriptRelPath(tm["module"], fieldPath+".transform.module"); err != nil {
			return err
		}
		if err := requireNonEmptyField(tm["export"], fieldPath+".transform.export"); err != nil {
			return err
		}
	}
	return nil
}

func validateActionRaw(action map[string]any, basePath string) error {
	if err := requireNonEmptyField(action["id"], basePath+".id"); err != nil {
		return err
	}
	if err := requireNonEmptyField(action["title"], basePath+".title"); err != nil {
		return err
	}
	if at, ok := action["advancedTitle"]; ok && at != nil {
		if err := requireNonEmptyField(at, basePath+".advancedTitle"); err != nil {
			return err
		}
	}
	if err := validateTextIconField(action["textIcon"], basePath+".textIcon"); err != nil {
		return err
	}
	cmd, _ := action["command"].(map[string]any)
	cmdExe, _ := cmd["executable"].(string)
	hasCommand := strings.TrimSpace(cmdExe) != ""

	vi, hasViewerInputKey := action["viewerInput"]
	viStr, _ := vi.(string)
	hasViewerInput := strings.TrimSpace(viStr) != ""
	if hasViewerInputKey && vi != nil && !hasViewerInput {
		return fmt.Errorf("Invalid %s.viewerInput: expected a non-empty control id.", basePath)
	}

	selRaw, hasSelectionKey := action["checkSelection"]
	hasSelection := hasSelectionKey && selRaw != nil
	if hasSelection {
		sel, ok := selRaw.(map[string]any)
		ctrl, _ := sel["control"].(string)
		kind := fmt.Sprint(sel["kind"])
		if !ok || strings.TrimSpace(ctrl) == "" || (kind != "all" && kind != "none" && kind != "recommended") {
			return fmt.Errorf("Invalid %s.checkSelection: expected a control id and a kind of all, none or recommended.", basePath)
		}
	}

	sfRaw, hasSetFieldsKey := action["setFields"]
	hasSetFields := hasSetFieldsKey && sfRaw != nil
	if hasSetFields {
		sf, ok := sfRaw.(map[string]any)
		if !ok || len(sf) == 0 {
			return fmt.Errorf("Invalid %s.setFields: expected an object of field ids and string values.", basePath)
		}
		for k, v := range sf {
			if strings.TrimSpace(k) == "" {
				return fmt.Errorf("Invalid %s.setFields: expected an object of field ids and string values.", basePath)
			}
			if _, ok := v.(string); !ok {
				return fmt.Errorf("Invalid %s.setFields: expected an object of field ids and string values.", basePath)
			}
		}
	}
	if op, ok := action["openPage"]; ok && op != nil && !hasSetFields {
		return fmt.Errorf("Invalid %s.openPage: only an action with setFields opens a page.", basePath)
	}

	kindCount := 0
	for _, b := range []bool{hasCommand, hasViewerInput, hasSelection, hasSetFields} {
		if b {
			kindCount++
		}
	}
	id := fmt.Sprint(action["id"])
	if kindCount > 1 {
		return fmt.Errorf("Action '%s' can define only one of command, viewerInput, checkSelection and setFields.", id)
	}
	if kindCount == 0 {
		return fmt.Errorf("Action '%s' must define a command executable, viewerInput, checkSelection or setFields.", id)
	}
	if rowVal, ok := action["row"]; ok && rowVal != nil {
		f, ok := rowVal.(float64)
		if !ok || f < 1 || f != math.Trunc(f) {
			return fmt.Errorf("Invalid %s.row: expected a positive integer.", basePath)
		}
	}
	if err := validateConditionsRaw(action["visibleWhen"], basePath+".visibleWhen"); err != nil {
		return err
	}
	if err := validateConditionsRaw(action["disabledWhen"], basePath+".disabledWhen"); err != nil {
		return err
	}
	if err := validateConfirmationRaw(action["confirm"], basePath+".confirm"); err != nil {
		return err
	}
	if so, ok := action["serverOperation"]; ok && so != nil {
		sm, ok := so.(map[string]any)
		opStr, _ := sm["operation"].(string)
		if !ok || !serverOperationRe.MatchString(opStr) {
			return fmt.Errorf("Invalid %s.serverOperation.operation: expected names separated by '/'.", basePath)
		}
		if params, exists := sm["parameters"]; exists && params != nil {
			if _, ok := params.(map[string]any); !ok {
				return fmt.Errorf("Invalid %s.serverOperation.parameters: expected an object.", basePath)
			}
		}
	}
	if pa, ok := action["prerequisiteArguments"]; ok && pa != nil && !isRawStringSlice(pa) {
		return fmt.Errorf("Invalid %s.prerequisiteArguments: expected an array of strings.", basePath)
	}
	if pi, ok := action["primaryInput"]; ok && pi != nil {
		if err := requireNonEmptyField(pi, basePath+".primaryInput"); err != nil {
			return err
		}
	}
	if rc, ok := action["resultCard"]; ok && rc != nil {
		if _, ok := rc.(bool); !ok {
			return fmt.Errorf("Invalid %s.resultCard: expected true or false.", basePath)
		}
	}
	if q, ok := action["quiet"]; ok && q != nil {
		qb, ok := q.(bool)
		if !ok {
			return fmt.Errorf("Invalid %s.quiet: expected true or false.", basePath)
		}
		if qb && !hasCommand {
			return fmt.Errorf("Invalid %s.quiet: only an action with a command runs quietly.", basePath)
		}
	}
	if oo, ok := action["openOutput"]; ok && oo != nil {
		arr, ok := oo.([]any)
		if !ok || len(arr) == 0 {
			return fmt.Errorf("Invalid %s.openOutput: expected a non-empty array of output roles.", basePath)
		}
		for _, item := range arr {
			s, ok := item.(string)
			if !ok || strings.TrimSpace(s) == "" {
				return fmt.Errorf("Invalid %s.openOutput: expected a non-empty array of output roles.", basePath)
			}
		}
	}
	return nil
}

func validateControlRaw(ctrl map[string]any, sectionPath string) error {
	id := fmt.Sprint(ctrl["id"])
	basePath := fmt.Sprintf("%s.controls.%s", sectionPath, id)
	if err := validateConditionsRaw(ctrl["visibleWhen"], basePath+".visibleWhen"); err != nil {
		return err
	}
	if err := requireNonEmptyField(ctrl["id"], basePath+".id"); err != nil {
		return err
	}
	if err := requireNonEmptyField(ctrl["label"], basePath+".label"); err != nil {
		return err
	}
	if p, ok := ctrl["persist"]; ok && p != nil {
		if _, ok := p.(bool); !ok {
			return fmt.Errorf("Invalid %s.persist: expected true or false.", basePath)
		}
	}
	if opts, ok := ctrl["options"].([]any); ok {
		if err := validateUniqueObjectIDs(opts, basePath+".options"); err != nil {
			return err
		}
		for _, ro := range opts {
			if om, ok := ro.(map[string]any); ok {
				if err := validateConditionsRaw(om["disabledWhen"], fmt.Sprintf("%s.options.%v.disabledWhen", basePath, om["id"])); err != nil {
					return err
				}
			}
		}
	}
	if cols, ok := ctrl["columns"].([]any); ok {
		if err := validateUniqueObjectIDs(cols, basePath+".columns"); err != nil {
			return err
		}
		for _, rc := range cols {
			if cm, ok := rc.(map[string]any); ok {
				if err := requireNonEmptyField(cm["title"], fmt.Sprintf("%s.columns.%v.title", basePath, cm["id"])); err != nil {
					return err
				}
			}
		}
	}
	if rows, ok := ctrl["rows"].([]any); ok {
		if err := validateUniqueObjectIDs(rows, basePath+".rows"); err != nil {
			return err
		}
	}
	if ras, ok := ctrl["rowActions"].([]any); ok {
		if err := validateUniqueObjectIDs(ras, basePath+".rowActions"); err != nil {
			return err
		}
		for _, rra := range ras {
			if am, ok := rra.(map[string]any); ok {
				if err := validateActionRaw(am, fmt.Sprintf("%s.rowActions.%v", basePath, am["id"])); err != nil {
					return err
				}
			}
		}
	}
	if rt, ok := ctrl["rowTemplate"].(map[string]any); ok {
		if err := requireNonEmptyField(rt["id"], basePath+".rowTemplate.id"); err != nil {
			return err
		}
	}
	if ds, ok := ctrl["dataSource"]; ok && ds != nil {
		if err := validateDataSourceRaw(ds, basePath+".dataSource"); err != nil {
			return err
		}
	}
	if cf, ok := ctrl["configFile"]; ok && cf != nil {
		cm, ok := cf.(map[string]any)
		if !ok {
			return fmt.Errorf("Invalid %s.configFile: expected an object.", basePath)
		}
		if err := requireNonEmptyField(cm["path"], basePath+".configFile.path"); err != nil {
			return err
		}
		if err := validateConfigFilePathField(cm["path"], basePath+".configFile.path"); err != nil {
			return err
		}
		if prevs, ok := cm["previousPaths"].([]any); ok {
			for i, pp := range prevs {
				if err := validateConfigFilePathField(pp, fmt.Sprintf("%s.configFile.previousPaths.%d", basePath, i)); err != nil {
					return err
				}
			}
		}
	}
	if settings, ok := ctrl["settings"].([]any); ok {
		if err := validateUniqueObjectIDs(settings, basePath+".settings"); err != nil {
			return err
		}
		for _, rs := range settings {
			sm, ok := rs.(map[string]any)
			if !ok {
				continue
			}
			sp := fmt.Sprintf("%s.settings.%v", basePath, sm["id"])
			if err := requireNonEmptyField(sm["id"], sp+".id"); err != nil {
				return err
			}
			if err := requireNonEmptyField(sm["label"], sp+".label"); err != nil {
				return err
			}
			if ds, ok := sm["dataSource"]; ok && ds != nil {
				if err := validateDataSourceRaw(ds, sp+".dataSource"); err != nil {
					return err
				}
			}
		}
	}
	return nil
}

func validatePageRaw(page map[string]any, pageIDs map[string]struct{}) error {
	pageID := fmt.Sprint(page["id"])
	base := fmt.Sprintf("pages.%s", pageID)
	if err := requireNonEmptyField(page["id"], base+".id"); err != nil {
		return err
	}
	if err := requireNonEmptyField(page["title"], base+".title"); err != nil {
		return err
	}
	if err := requireNonEmptyField(page["summary"], base+".summary"); err != nil {
		return err
	}
	if err := validateTextIconField(page["textIcon"], base+".textIcon"); err != nil {
		return err
	}
	sections, ok := page["sections"].([]any)
	if !ok || len(sections) == 0 {
		return fmt.Errorf("Page '%s' must define at least one section.", pageID)
	}
	if err := validateUniqueObjectIDs(sections, base+".sections"); err != nil {
		return err
	}
	for _, rs := range sections {
		sm, ok := rs.(map[string]any)
		if !ok {
			return fmt.Errorf("Invalid section in page '%s'.", pageID)
		}
		secID := fmt.Sprint(sm["id"])
		sbase := fmt.Sprintf("pages.%s.sections.%s", pageID, secID)
		if err := requireNonEmptyField(sm["id"], sbase+".id"); err != nil {
			return err
		}
		if err := validateTextIconField(sm["textIcon"], sbase+".textIcon"); err != nil {
			return err
		}
		if err := validateConditionsRaw(sm["visibleWhen"], sbase+".visibleWhen"); err != nil {
			return err
		}
		if ds, ok := sm["dataSource"]; ok && ds != nil {
			if err := validateDataSourceRaw(ds, sbase+".dataSource"); err != nil {
				return err
			}
		}
		if pl, ok := sm["pageLink"]; ok && pl != nil {
			if err := requireNonEmptyField(sm["title"], fmt.Sprintf("%s.%s.title", pageID, secID)); err != nil {
				return err
			}
			ps, _ := pl.(string)
			if _, exists := pageIDs[ps]; !exists {
				return fmt.Errorf("Unknown page link: %s.%s → %v", pageID, secID, pl)
			}
		}
		if ctrls, ok := sm["controls"].([]any); ok {
			if err := validateUniqueObjectIDs(ctrls, sbase+".controls"); err != nil {
				return err
			}
			for _, rc := range ctrls {
				if cm, ok := rc.(map[string]any); ok {
					if err := validateControlRaw(cm, sbase); err != nil {
						return err
					}
				}
			}
		}
		if acts, ok := sm["actions"].([]any); ok {
			if err := validateUniqueObjectIDs(acts, sbase+".actions"); err != nil {
				return err
			}
			for _, ra := range acts {
				if am, ok := ra.(map[string]any); ok {
					if err := validateActionRaw(am, fmt.Sprintf("%s.actions.%v", sbase, am["id"])); err != nil {
						return err
					}
				}
			}
		}
	}
	return nil
}

func validateSetupToolVersionFiles(ctx context.Context, manifest *BundleManifest, bundleRoot string) error {
	checkSteps := func(steps []SetupStep) error {
		for _, step := range steps {
			if step.ToolVersionFile == "" {
				continue
			}
			data, err := confined.ReadRegularInRootNoFollow(ctx, bundleRoot, step.ToolVersionFile, 64*1024, nil)
			if err != nil {
				return fmt.Errorf("read toolVersionFile %s for step %s: %w", step.ToolVersionFile, step.ID, err)
			}
			if strings.TrimSpace(string(data)) == "" {
				return fmt.Errorf("toolVersionFile %s for step %s is empty", step.ToolVersionFile, step.ID)
			}
		}
		return nil
	}
	if manifest.Setup != nil {
		if err := checkSteps(manifest.Setup.Steps); err != nil {
			return err
		}
	}
	if manifest.Uninstall != nil {
		if err := checkSteps(manifest.Uninstall.Steps); err != nil {
			return err
		}
	}
	return nil
}

// ValidatePlatformScriptSets verifies that every per-platform subfolder under bundleRoot/scripts/
// supplies all scripts referenced by manifest for those platforms.
func ValidatePlatformScriptSets(bundleRoot string, manifest *BundleManifest) error {
	allStems := referencedScriptStems(manifest, nil)
	if len(allStems) == 0 {
		return nil
	}
	scriptsRoot := filepath.Join(bundleRoot, "scripts")
	folders := platformScriptSetFolders(scriptsRoot)
	if len(folders) == 0 {
		return nil
	}
	shared := scriptStemsInDir(scriptsRoot)
	for _, folder := range folders {
		plats := platformsForScriptFolder(folder, scriptsRoot)
		required := referencedScriptStems(manifest, plats)
		if len(required) == 0 {
			continue
		}
		present := make(map[string]struct{}, len(shared))
		for s := range shared {
			present[s] = struct{}{}
		}
		for s := range scriptStemsInDir(folder) {
			present[s] = struct{}{}
		}
		var missing []string
		for req := range required {
			if _, ok := present[req]; !ok {
				missing = append(missing, req)
			}
		}
		if len(missing) > 0 {
			sort.Strings(missing)
			rel, err := filepath.Rel(bundleRoot, folder)
			if err != nil {
				rel = folder
			}
			return fmt.Errorf("Platform script folder %s is missing required scripts: %s", filepath.ToSlash(rel), strings.Join(missing, ", "))
		}
	}
	return nil
}

func platformScriptSetFolders(scriptsRoot string) []string {
	entries, err := os.ReadDir(scriptsRoot)
	if err != nil {
		return nil
	}
	var folders []string
	for _, entry := range entries {
		if !entry.IsDir() {
			continue
		}
		if _, ok := platformFolderSet[entry.Name()]; !ok {
			continue
		}
		dir := filepath.Join(scriptsRoot, entry.Name())
		folders = append(folders, dir)
		if entry.Name() == "linux" {
			if subEntries, err := os.ReadDir(dir); err == nil {
				for _, sub := range subEntries {
					if sub.IsDir() {
						folders = append(folders, filepath.Join(dir, sub.Name()))
					}
				}
			}
		}
	}
	sort.Strings(folders)
	return folders
}

func platformsForScriptFolder(folder, scriptsRoot string) []string {
	rel, err := filepath.Rel(scriptsRoot, folder)
	if err != nil {
		return nil
	}
	first := strings.Split(filepath.ToSlash(rel), "/")[0]
	switch first {
	case "windows":
		return []string{"windows"}
	case "macos":
		return []string{"macos"}
	case "linux":
		return []string{"linux"}
	case "posix":
		return []string{"macos", "linux"}
	default:
		return nil
	}
}

func scriptStemsInDir(dir string) map[string]struct{} {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil
	}
	out := make(map[string]struct{})
	for _, e := range entries {
		if e.IsDir() {
			continue
		}
		if stem := scriptFileStem(e.Name()); stem != "" {
			out[stem] = struct{}{}
		}
	}
	return out
}

func scriptFileStem(fileName string) string {
	ext := strings.ToLower(filepath.Ext(fileName))
	if _, ok := scriptExtensionStems[ext]; ok {
		return strings.TrimSuffix(fileName, filepath.Ext(fileName))
	}
	return ""
}

func extractScriptRef(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return ""
	}
	norm := strings.ReplaceAll(trimmed, "\\", "/")
	for _, prefix := range []string{"{{bundleRoot}}/", "{{bundleWorkspace}}/", "./"} {
		norm = strings.TrimPrefix(norm, prefix)
	}
	if strings.HasPrefix(norm, "scripts/") {
		return norm
	}
	return ""
}

func setupStepAppliesToAny(step SetupStep, platforms []string) bool {
	if len(platforms) == 0 || len(step.Platforms) == 0 {
		return true
	}
	for _, target := range platforms {
		for _, declared := range step.Platforms {
			norm := validSetupPlatforms[strings.ToLower(strings.TrimSpace(declared))]
			if norm == target || (norm == "posix" && (target == "macos" || target == "linux")) {
				return true
			}
		}
	}
	return false
}

func referencedScriptStems(manifest *BundleManifest, platforms []string) map[string]struct{} {
	stems := make(map[string]struct{})
	addRef := func(raw string) {
		if ref := extractScriptRef(raw); ref != "" {
			if stem := scriptFileStem(filepath.Base(ref)); stem != "" {
				stems[stem] = struct{}{}
			}
		}
	}
	if manifest.JobServer != nil {
		addRef(manifest.JobServer.Command.Executable)
	}
	if manifest.Prerequisites != nil {
		addRef(manifest.Prerequisites.Command.Executable)
		for exe := range manifest.Prerequisites.Executables {
			addRef(exe)
		}
	}
	if manifest.Setup != nil {
		for _, step := range manifest.Setup.Steps {
			if _, isScript := scriptSetupStepKindSet[step.Kind]; isScript && setupStepAppliesToAny(step, platforms) {
				addRef(step.Value)
			}
		}
	}
	if manifest.Uninstall != nil {
		for _, step := range manifest.Uninstall.Steps {
			if _, isScript := scriptSetupStepKindSet[step.Kind]; isScript && setupStepAppliesToAny(step, platforms) {
				addRef(step.Value)
			}
		}
	}
	for _, page := range manifest.Pages {
		for _, sec := range page.Sections {
			if sec.DataSource != nil {
				addRef(sec.DataSource.Path)
			}
			for _, act := range sec.Actions {
				if act.Command != nil {
					addRef(act.Command.Executable)
				}
			}
			for _, ctrl := range sec.Controls {
				if ctrl.DataSource != nil {
					addRef(ctrl.DataSource.Path)
				}
				for _, act := range ctrl.RowActions {
					if act.Command != nil {
						addRef(act.Command.Executable)
					}
				}
				for _, setting := range ctrl.Settings {
					if setting.DataSource != nil {
						addRef(setting.DataSource.Path)
					}
				}
			}
		}
	}
	return stems
}
