package server

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

var errWorkspaceLocationSave = errors.New("could not save moved workspace location")

func isSameOrInsidePath(parent, child string) bool {
	p := filepath.Clean(parent)
	c := filepath.Clean(child)
	rel, err := filepath.Rel(p, c)
	if err != nil {
		return false
	}
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)))
}

func relocatePathPrefix(value, from, to string) string {
	cleanVal := filepath.Clean(value)
	cleanFrom := filepath.Clean(from)
	if !isSameOrInsidePath(cleanFrom, cleanVal) {
		return value
	}
	rel, err := filepath.Rel(cleanFrom, cleanVal)
	if err != nil {
		return value
	}
	if rel == "." {
		return filepath.Clean(to)
	}
	return filepath.Join(filepath.Clean(to), rel)
}

func relocateAnyStrings(v any, from, to string) any {
	out, _ := relocateAnyStringsChanged(v, from, to)
	return out
}

func relocateAnyStringsChanged(v any, from, to string) (any, bool) {
	switch x := v.(type) {
	case string:
		if x == "" {
			return x, false
		}
		if filepath.IsAbs(x) && isSameOrInsidePath(from, x) {
			next := relocatePathPrefix(x, from, to)
			return next, next != x
		}
		return x, false
	case []any:
		out := make([]any, len(x))
		changed := false
		for i, item := range x {
			next, ch := relocateAnyStringsChanged(item, from, to)
			out[i] = next
			if ch {
				changed = true
			}
		}
		return out, changed
	case map[string]any:
		out := make(map[string]any, len(x))
		changed := false
		for k, val := range x {
			next, ch := relocateAnyStringsChanged(val, from, to)
			out[k] = next
			if ch {
				changed = true
			}
		}
		return out, changed
	default:
		return v, false
	}
}

func slicePrefixEqual(prefix, full []any) bool {
	if len(full) < len(prefix) {
		return false
	}
	for i := range prefix {
		if !reflect.DeepEqual(prefix[i], full[i]) {
			return false
		}
	}
	return true
}

// revertRelocatedValue performs a 3-way rollback merge of (orig, written, cur) for config.toml
// when another writer modified the file between forward relocation and rollback. Only values
// that our forward move rewrote (orig != written) and that still hold our rewritten value
// (cur == written) are reverted to orig; all concurrent edits, added keys/elements, and
// pre-existing destination paths are preserved.
func revertRelocatedValue(orig, written, cur any) (any, bool) {
	switch c := cur.(type) {
	case string:
		o, oOK := orig.(string)
		w, wOK := written.(string)
		if oOK && wOK && o != w && c == w {
			return o, true
		}
		return cur, false
	case map[string]any:
		oMap, oOK := orig.(map[string]any)
		wMap, wOK := written.(map[string]any)
		if !oOK || !wOK {
			return cur, false
		}
		out := make(map[string]any, len(c))
		changed := false
		for k, cv := range c {
			ov, hasO := oMap[k]
			wv, hasW := wMap[k]
			if hasO && hasW {
				rv, ch := revertRelocatedValue(ov, wv, cv)
				out[k] = rv
				if ch {
					changed = true
				}
			} else {
				out[k] = cv
			}
		}
		if !changed {
			return cur, false
		}
		return out, true
	case []any:
		oSlice, oOK := orig.([]any)
		wSlice, wOK := written.([]any)
		if !oOK || !wOK || len(oSlice) != len(wSlice) {
			return cur, false
		}
		out := make([]any, len(c))
		copy(out, c)
		changed := false

		// Match by position when the slice has an unchanged prefix (including pure appends),
		// recursing into nested maps/tables and slices while leaving any appended suffix untouched.
		if len(c) >= len(wSlice) && slicePrefixEqual(wSlice, c) {
			for i := range wSlice {
				rv, ch := revertRelocatedValue(oSlice[i], wSlice[i], c[i])
				out[i] = rv
				if ch {
					changed = true
				}
			}
			if !changed {
				return cur, false
			}
			return out, true
		}

		// For modified same-length slices, apply positional matching to exact matches and
		// non-string elements (such as nested tables/slices), leaving unmatched string slots
		// (e.g. swapped/reordered paths) for the unambiguous string-value fallback below.
		matchedIdx := make([]bool, len(c))
		consumedWritten := make(map[string]int)
		if len(c) == len(wSlice) {
			for i := range wSlice {
				_, isStr := c[i].(string)
				if !isStr || reflect.DeepEqual(c[i], wSlice[i]) {
					rv, ch := revertRelocatedValue(oSlice[i], wSlice[i], c[i])
					out[i] = rv
					if ch {
						changed = true
						if ws, ok := wSlice[i].(string); ok {
							consumedWritten[ws]++
						}
					}
					matchedIdx[i] = true
				}
			}
		}

		// Unambiguous string-value fallback for unmatched slots (swapped same-length slices,
		// removals, or prepends): revert only where every occurrence of the written string
		// came from the same orig != written rewrite and unmatched cur copies do not exceed
		// remaining unconsumed rewrites. Ambiguous cases are preserved conservatively.
		type rewriteMapping struct {
			orig      string
			count     int
			ambiguous bool
		}
		mappings := make(map[string]*rewriteMapping)
		for i := range wSlice {
			ws, wStr := wSlice[i].(string)
			os, oStr := oSlice[i].(string)
			if !wStr || !oStr {
				continue
			}
			m := mappings[ws]
			if os == ws {
				if m == nil {
					mappings[ws] = &rewriteMapping{ambiguous: true}
				} else {
					m.ambiguous = true
				}
				continue
			}
			if m == nil {
				mappings[ws] = &rewriteMapping{orig: os, count: 1}
			} else if m.ambiguous || m.orig != os {
				m.ambiguous = true
			} else {
				m.count++
			}
		}
		curCounts := make(map[string]int)
		for i, item := range out {
			if matchedIdx[i] {
				continue
			}
			if cs, ok := item.(string); ok {
				curCounts[cs]++
			}
		}
		for i, item := range out {
			if matchedIdx[i] {
				continue
			}
			if cs, ok := item.(string); ok {
				if m := mappings[cs]; m != nil && !m.ambiguous {
					remaining := m.count - consumedWritten[cs]
					if remaining > 0 && curCounts[cs] <= remaining {
						out[i] = m.orig
						changed = true
					}
				}
			}
		}
		if !changed {
			return cur, false
		}
		return out, true
	default:
		return cur, false
	}
}

func isDirEmptyOrMissing(dir string) (bool, error) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return true, nil
		}
		return false, err
	}
	return len(entries) == 0, nil
}

func copyDirWithProgress(ctx context.Context, from, to string, emit func(map[string]any)) error {
	var totalBytes int64
	err := filepath.WalkDir(from, func(path string, d fs.DirEntry, werr error) error {
		if werr != nil {
			return werr
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if d.Type().IsRegular() {
			if info, err := d.Info(); err == nil {
				totalBytes += info.Size()
			}
		}
		return nil
	})
	if err != nil {
		return err
	}

	var copiedBytes int64
	lastPercent := -1
	reportProgress := func() {
		if emit == nil {
			return
		}
		pct := 100
		if totalBytes > 0 {
			pct = int((copiedBytes * 100) / totalBytes)
			if pct > 99 {
				pct = 99
			}
		}
		if pct != lastPercent {
			lastPercent = pct
			emit(map[string]any{"type": "progress", "percent": pct})
		}
	}

	if err := os.MkdirAll(to, 0o755); err != nil {
		return err
	}
	err = filepath.WalkDir(from, func(srcPath string, d fs.DirEntry, werr error) error {
		if werr != nil {
			return werr
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		rel, err := filepath.Rel(from, srcPath)
		if err != nil {
			return err
		}
		dstPath := filepath.Join(to, rel)
		if d.Type()&os.ModeSymlink != 0 {
			target, err := os.Readlink(srcPath)
			if err != nil {
				return err
			}
			return os.Symlink(target, dstPath)
		}
		if d.IsDir() {
			info, err := d.Info()
			mode := os.FileMode(0o755)
			if err == nil && info.Mode().Perm() != 0 {
				mode = info.Mode().Perm()
			}
			return os.MkdirAll(dstPath, mode)
		}
		if !d.Type().IsRegular() {
			return nil
		}
		info, err := d.Info()
		if err != nil {
			return err
		}
		in, err := os.Open(srcPath)
		if err != nil {
			return err
		}
		defer in.Close()
		out, err := os.OpenFile(dstPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, info.Mode().Perm())
		if err != nil {
			return err
		}
		n, cerr := io.Copy(out, in)
		if serr := out.Sync(); cerr == nil {
			cerr = serr
		}
		if clerr := out.Close(); cerr == nil {
			cerr = clerr
		}
		if cerr != nil {
			return cerr
		}
		_ = os.Chtimes(dstPath, info.ModTime(), info.ModTime())
		copiedBytes += n
		reportProgress()
		return nil
	})
	if err != nil {
		return err
	}
	if emit != nil {
		emit(map[string]any{"type": "progress", "percent": 100})
	}
	return nil
}

func (s *Server) moveDirectoryTree(ctx context.Context, from, to string, emit func(map[string]any)) (remainingSource string, err error) {
	rename := os.Rename
	if s.renameForMove != nil {
		rename = s.renameForMove
	}
	if err := os.MkdirAll(filepath.Dir(to), 0o755); err != nil {
		return "", err
	}
	// Remove an empty pre-existing target directory so os.Rename succeeds cleanly.
	_ = os.Remove(to)
	if err := rename(from, to); err == nil {
		if emit != nil {
			emit(map[string]any{"type": "progress", "percent": 100})
		}
		return "", nil
	}
	// Cross-volume fallback: copy everything first, then retire the original to a recovery folder.
	if err := copyDirWithProgress(ctx, from, to, emit); err != nil {
		_ = os.RemoveAll(to)
		return "", err
	}
	recovery := fmt.Sprintf("%s.moved-%d", from, time.Now().UnixMilli())
	if rerr := rename(from, recovery); rerr != nil {
		return from, nil
	}
	return recovery, nil
}

func (s *Server) defaultMoveWorkspace(
	ctx context.Context,
	bundleRoot string,
	manifest *runner.BundleManifest,
	target WorkspaceMoveTarget,
	emit func(map[string]any),
) (newWorkspaceDir string, remainingSource string, err error) {
	if target.ControlID != "" && target.Key != "" {
		rem, merr := s.defaultMoveSettingFolder(ctx, bundleRoot, manifest, target, emit)
		return "", rem, merr
	}

	from := s.activeWorkspaceDir()
	if from == "" {
		return "", "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "This bundle has no users workspace to move.", Code: "usage"}
	}
	from = filepath.Clean(from)

	dest := strings.TrimSpace(target.Folder)
	if dest == "" {
		if manifest != nil && manifest.DefaultUsersWorkspace != "" {
			dest = runner.ExpandPathTokens(manifest.DefaultUsersWorkspace, bundleRoot, from, s.cfg.AppSupportDir, "")
		}
		if dest == "" {
			return "", "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a target folder path.", Code: "usage"}
		}
	}
	if !filepath.IsAbs(dest) {
		return "", "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "The users workspace folder must be an absolute path.", Code: "usage"}
	}
	dest = filepath.Clean(dest)

	if bundleRoot != "" && isSameOrInsidePath(bundleRoot, from) && from == filepath.Clean(bundleRoot) {
		return "", "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "This bundle has no separate users workspace to move.", Code: "usage"}
	}
	if from == dest {
		return dest, "", nil
	}
	if isSameOrInsidePath(from, dest) || isSameOrInsidePath(dest, from) {
		return "", "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "Target folder cannot overlap with the current workspace.", Code: "usage"}
	}
	if bundleRoot != "" && (isSameOrInsidePath(bundleRoot, dest) || isSameOrInsidePath(dest, bundleRoot)) {
		return "", "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "Target folder cannot overlap with the bundle folder.", Code: "usage"}
	}
	empty, eerr := isDirEmptyOrMissing(dest)
	if eerr != nil {
		return "", "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "Could not inspect target folder: " + eerr.Error(), Code: "usage"}
	}
	if !empty {
		return "", "", &auth.HTTPError{Status: http.StatusConflict, Message: "Target folder must be empty.", Code: "target_not_empty"}
	}
	if s.mcpHandler != nil {
		return "", "", &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "workspace_move_unsupported",
			Message: "Workspace moves are not available while MCP mode is active.",
		}
	}

	// Preflight bundle state.json confinement/readability BEFORE moving any workspace files
	// so symlinked, non-regular, or online-only state files fail cleanly with zero disk churn.
	if bundleRoot != "" {
		if _, _, serr := s.readBundleStateConfined(ctx, bundleRoot); serr != nil {
			return "", "", mapBundleStateError(serr)
		}
	}

	// Stop active tracked commands and managed job server before moving files.
	stopCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	if jm := s.currentJobManager(); jm != nil {
		if serr := jm.Stop(stopCtx, nil); serr != nil {
			return "", "", fmt.Errorf("stop job server before workspace move: %w", serr)
		}
	}
	if s.pm != nil {
		if serr := s.pm.TerminateAll(stopCtx); serr != nil {
			return "", "", fmt.Errorf("stop running commands before workspace move: %w", serr)
		}
	}

	// Check whether from itself is a real directory (not a symlink) BEFORE moving so
	// rollback knows whether directory contents moved with the rename or stayed in place.
	linfo, lerr := os.Lstat(from)
	movedDirItself := lerr == nil && linfo.Mode()&os.ModeSymlink == 0 && linfo.IsDir()

	// Move workspace directory if it exists on disk, else create the target directory.
	movedFromDisk := false
	createdDestOnly := false
	if _, serr := os.Stat(from); serr == nil {
		remainingSource, err = s.moveDirectoryTree(ctx, from, dest, emit)
		if err != nil {
			return "", "", err
		}
		movedFromDisk = true
	} else if errors.Is(serr, os.ErrNotExist) {
		if err := os.MkdirAll(dest, 0o755); err != nil {
			return "", "", err
		}
		createdDestOnly = true
		if emit != nil {
			emit(map[string]any{"type": "progress", "percent": 100})
		}
	} else {
		return "", "", serr
	}

	var (
		origCfgBytes        []byte
		writtenCfgBytes     []byte
		haveWrittenCfgBytes bool
		origCfgDoc          map[string]any
		writtenCfgDoc       map[string]any
		origCfgMode         os.FileMode = 0o600
		origCfgTarget       string
		rewroteCfg          bool
		rewriteErr          error
	)

	canonFrom, ferr := auth.RealPathAllowingMissing(from)
	if ferr != nil || canonFrom == "" {
		canonFrom = filepath.Clean(from)
	}
	canonDest, derr := auth.RealPathAllowingMissing(dest)
	if derr != nil || canonDest == "" {
		canonDest = filepath.Clean(dest)
	}

	// Rewrite path references inside the moved config.toml (if it exists), snapshotting
	// the exact canonical target, original bytes/doc, and written bytes/doc first so
	// rollback restores verbatim when untouched and preserves concurrent edits otherwise.
	movedCfg := filepath.Join(dest, "config.toml")
	if info, serr := os.Stat(movedCfg); serr == nil {
		if perm := info.Mode().Perm(); perm != 0 {
			origCfgMode = perm
		}
		rewriteErr = auth.WithSettingsFileLock(movedCfg, func(lockedTarget string) error {
			raw, rerr := os.ReadFile(lockedTarget)
			if rerr != nil {
				return rerr
			}
			doc, derr := readConfigTOMLDoc(lockedTarget)
			if derr != nil {
				return derr
			}
			relocatedVal, changed := relocateAnyStringsChanged(doc, from, dest)
			if !changed {
				return nil
			}
			relocated, _ := relocatedVal.(map[string]any)
			if relocated == nil {
				relocated = doc
			}
			if werr := writeConfigTOMLDocAtomically(lockedTarget, relocated); werr != nil {
				return werr
			}
			writtenRaw, wrerr := os.ReadFile(lockedTarget)
			origCfgBytes = raw
			if wrerr == nil {
				writtenCfgBytes = writtenRaw
				haveWrittenCfgBytes = true
			}
			origCfgDoc = doc
			writtenCfgDoc = relocated
			origCfgTarget = filepath.Clean(lockedTarget)
			rewroteCfg = true
			return nil
		})
	}

	restoreConfig := func(target string) error {
		return auth.WithSettingsFileLock(target, func(lockedTarget string) error {
			curBytes, rerr := os.ReadFile(lockedTarget)
			if rerr != nil {
				return rerr
			}
			if haveWrittenCfgBytes && bytes.Equal(curBytes, writtenCfgBytes) {
				return writeFileAtomic(lockedTarget, origCfgBytes, origCfgMode)
			}
			// Another writer modified config.toml between our forward rewrite and rollback.
			// Preserve their save and revert only the path references our forward move rewrote
			// that still hold our rewritten values.
			curDoc, derr := readConfigTOMLDoc(lockedTarget)
			if derr != nil {
				return fmt.Errorf("preserved concurrent edit to config.toml (could not parse to revert paths: %w)", derr)
			}
			reverted, changed := revertRelocatedValue(origCfgDoc, writtenCfgDoc, curDoc)
			if !changed {
				return nil
			}
			revertedDoc, ok := reverted.(map[string]any)
			if !ok {
				return nil
			}
			return writeConfigTOMLDocAtomically(lockedTarget, revertedDoc)
		})
	}

	rollbackMove := func() (bool, error) {
		if createdDestOnly {
			return os.Remove(dest) == nil, nil
		}
		if !movedFromDisk {
			return true, nil
		}
		if remainingSource == "" {
			if rerr := os.Rename(dest, from); rerr == nil {
				if rewroteCfg {
					restoreTarget := origCfgTarget
					if movedDirItself && isSameOrInsidePath(canonDest, origCfgTarget) {
						restoreTarget = relocatePathPrefix(origCfgTarget, canonDest, canonFrom)
					}
					if cerr := restoreConfig(restoreTarget); cerr != nil {
						return true, cerr
					}
				}
				return true, nil
			}
			return false, nil
		}
		if rerr := os.Rename(remainingSource, from); rerr == nil {
			_ = os.RemoveAll(dest)
			remainingSource = ""
			if rewroteCfg && !(movedDirItself && isSameOrInsidePath(canonDest, origCfgTarget)) {
				if cerr := restoreConfig(origCfgTarget); cerr != nil {
					return true, cerr
				}
			}
			return true, nil
		}
		return false, nil
	}

	if rewriteErr != nil {
		if rolledBack, restoreErr := rollbackMove(); rolledBack {
			return "", "", errors.Join(rewriteErr, restoreErr)
		}
		return dest, remainingSource, rewriteErr
	}

	// Rewrite path references in bundle state.json (confined inside bundleRoot).
	if bundleRoot != "" {
		_, status, serr := s.readBundleStateConfined(ctx, bundleRoot)
		if serr != nil {
			mapped := mapBundleStateError(serr)
			if rolledBack, restoreErr := rollbackMove(); rolledBack {
				if restoreErr != nil {
					return "", "", fmt.Errorf("%w (also failed to restore config.toml: %v)", mapped, restoreErr)
				}
				return "", "", mapped
			}
			return dest, remainingSource, mapped
		}
		if status == bundleStateOK {
			_, perr := s.saveBundleStatePatchIf(bundleRoot, nil, func() error {
				s.bundleMu.RLock()
				defer s.bundleMu.RUnlock()
				if s.setupContextChanging || (s.bundleRoot != "" && s.bundleRoot != bundleRoot) {
					return &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}
				}
				return nil
			}, func(current map[string]any) error {
				// Relocate the latest state under the lock, including jobs saved during the move.
				for key, value := range current {
					current[key] = relocateAnyStrings(value, from, dest)
				}
				return nil
			})
			if perr != nil {
				if rolledBack, restoreErr := rollbackMove(); rolledBack {
					if restoreErr != nil {
						return "", "", fmt.Errorf("%w (also failed to restore config.toml: %v)", perr, restoreErr)
					}
					return "", "", perr
				}
				return dest, remainingSource, perr
			}
		}
	}

	// Persist the relocated workspace path in app settings.
	if err := s.persistUsersWorkspace(bundleRoot, manifest, dest); err != nil {
		return dest, remainingSource, fmt.Errorf("%w: %w", errWorkspaceLocationSave, err)
	}

	return dest, remainingSource, nil
}

func (s *Server) persistUsersWorkspace(bundleRoot string, manifest *runner.BundleManifest, dest string) error {
	bundleKey := bundleRoot
	if manifest != nil && manifest.ID != "" {
		bundleKey = runner.SafePathComponent(manifest.ID)
	}
	if bundleKey == "" || dest == "" {
		return nil
	}
	return s.updateAppSettingsMap(func(m map[string]any) {
		wsMap, _ := m["usersWorkspaces"].(map[string]any)
		if wsMap == nil {
			wsMap = make(map[string]any)
		}
		wsMap[bundleKey] = dest
		m["usersWorkspaces"] = wsMap
	})
}

func (s *Server) defaultMoveSettingFolder(
	ctx context.Context,
	bundleRoot string,
	manifest *runner.BundleManifest,
	target WorkspaceMoveTarget,
	emit func(map[string]any),
) (string, error) {
	ctrl, err := runner.FindConfigEditorControl(manifest, target.ControlID)
	if err != nil {
		return "", &auth.HTTPError{Status: http.StatusBadRequest, Message: err.Error(), Code: "usage"}
	}
	var setting *runner.ConfigSetting
	for i := range ctrl.Settings {
		key := ctrl.Settings[i].Key
		if key == "" {
			key = ctrl.Settings[i].ID
		}
		if key == target.Key {
			setting = &ctrl.Settings[i]
			break
		}
	}
	if setting == nil || (!setting.MoveContents && setting.Kind != "path") {
		return "", &auth.HTTPError{Status: http.StatusBadRequest, Message: target.Key + " is not a folder the app can move.", Code: "usage"}
	}
	wsDir := s.activeWorkspaceDir()
	expandedFolder := runner.ExpandPathTokens(target.Folder, bundleRoot, wsDir, s.cfg.AppSupportDir, "")
	if expandedFolder == "" || !filepath.IsAbs(expandedFolder) {
		return "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "The new folder must be an absolute path.", Code: "usage"}
	}
	dest := filepath.Clean(expandedFolder)

	cfgPath, herr := resolveClassicConfigPath(ctrl, "", bundleRoot, wsDir, s.cfg.AppSupportDir)
	if herr != nil {
		return "", herr
	}
	var remaining string
	err = auth.WithSettingsFileLock(cfgPath, func(lockedTarget string) error {
		doc, rerr := readConfigTOMLDoc(lockedTarget)
		if rerr != nil {
			return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read config file.", Code: "config_read_failed"}
		}
		rawCur := doc[target.Key]
		if rawCur == nil {
			rawCur = setting.Value
		}
		curStr, _ := rawCur.(string)
		current := ""
		if curStr != "" {
			current = filepath.Clean(runner.ExpandPathTokens(curStr, bundleRoot, wsDir, s.cfg.AppSupportDir, cfgPath))
		}

		if target.Expected != nil {
			expPath, _ := target.Expected["path"].(string)
			expTarget, _ := target.Expected["target"].(string)
			expVal, _ := target.Expected["value"].(string)
			expValResolved := runner.ResolveUserPath(expVal, bundleRoot)
			curResolved := runner.ResolveUserPath(current, bundleRoot)
			if (expPath != "" && expPath != cfgPath) ||
				(expTarget != "" && expTarget != lockedTarget) ||
				(expVal != "" && expValResolved != curResolved) {
				return &auth.HTTPError{Status: http.StatusConflict, Message: "workspaceMoveStale", Code: "workspaceMoveStale"}
			}
		}

		moved := false
		if current != "" && filepath.IsAbs(current) && current != dest {
			if isSameOrInsidePath(current, dest) || isSameOrInsidePath(dest, current) {
				return &auth.HTTPError{Status: http.StatusBadRequest, Message: "Target folder cannot overlap with the current folder.", Code: "usage"}
			}
			if empty, _ := isDirEmptyOrMissing(current); !empty {
				destEmpty, derr := isDirEmptyOrMissing(dest)
				if derr != nil || !destEmpty {
					return &auth.HTTPError{Status: http.StatusConflict, Message: "Target folder must be empty.", Code: "target_not_empty"}
				}
				var moveErr error
				remaining, moveErr = s.moveDirectoryTree(ctx, current, dest, emit)
				if moveErr != nil {
					return moveErr
				}
				moved = true
			}
		}
		if target.Key == "mygenomes_library" {
			delete(doc, "dataset_library")
			delete(doc, "genome_library")
		}
		doc[target.Key] = dest
		writeErr := writeConfigTOMLDocAtomically(lockedTarget, doc)
		if writeErr == nil || !moved {
			return writeErr
		}
		// Cross-volume moves retire the original beside its previous location.
		restoreFrom := dest
		if remaining != "" {
			restoreFrom = remaining
		}
		if restoreFrom != current {
			if restoreErr := restoreSettingFolder(restoreFrom, current); restoreErr != nil {
				return fmt.Errorf("%w (could not restore folder from %s: %v)", writeErr, restoreFrom, restoreErr)
			}
		}
		if remaining != "" {
			remaining = ""
			if cleanupErr := os.RemoveAll(dest); cleanupErr != nil {
				return fmt.Errorf("%w (could not remove copied folder %s: %v)", writeErr, dest, cleanupErr)
			}
		}
		return writeErr
	})
	return remaining, err
}
