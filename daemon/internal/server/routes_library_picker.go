package server

import (
	"fmt"
	"net/http"
	"path/filepath"
	"runtime"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

// Bind a desktop catalog to its workspace, including moves that don't change
// the catalog version. This is a freshness check, not an access credential.
func (s *Server) pickerScope(ws workspaceSnapshot, version string) string {
	s.bundleMu.RLock()
	defer s.bundleMu.RUnlock()
	return fmt.Sprintf("%d:%s:%s", ws.generation, s.workspaceMoveRevision, version)
}

func (s *Server) handleLibraryPickerMatch(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	owner := s.acquireRequestWorkspace(w, false)
	if owner == nil {
		return
	}
	defer owner.Release()
	body, herr := s.readLibraryMutationJSON(r, []string{"scope", "path", "person_id"}, nil)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	scope, _ := body["scope"].(string)
	path, _ := body["path"].(string)
	person, ok := body["person_id"].(string)
	result := map[string]string{}
	if ok && s.assertCurrentWorkspaceRevisionHeader(r) == nil {
		match := s.resolvePickerMatch(r, owner.mustSnapshot(), scope, path, person)
		if match != nil {
			result["file_id"] = match.FileID
			result["person_id"] = match.PersonID
		}
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, result)
}

func (s *Server) resolvePickerMatch(r *http.Request, ws workspaceSnapshot, scope, path, person string) *library.PickerCandidate {
	if runtime.GOOS != "windows" || ws.nativeLibrary == nil || !isLocalAbsolutePath(path) {
		return nil
	}
	path = filepath.FromSlash(path)
	version := ws.nativeLibrary.PickerVersion()
	if version == "" || scope != s.pickerScope(ws, version) || path != filepath.Clean(path) || !filepath.IsLocal(path[3:]) {
		return nil
	}
	candidates := ws.nativeLibrary.PickerCandidates(version, path, person)
	if len(candidates) == 0 {
		return nil
	}
	roots, err := s.allowedPathsWithSnapshot(r.Context(), ws)
	if err != nil {
		return nil
	}
	match := livePickerMatch(path, candidates, roots)
	if r.Context().Err() != nil || !s.isCurrentWorkspace(ws.generation) || scope != s.pickerScope(ws, ws.nativeLibrary.PickerVersion()) {
		return nil
	}
	return match
}

func livePickerMatch(path string, candidates []library.PickerCandidate, roots []string) *library.PickerCandidate {
	typed, ok := pickerIdentity(path, roots)
	if !ok {
		return nil
	}
	var match *library.PickerCandidate
	for i, candidate := range candidates {
		id, ok := pickerIdentity(candidate.Location, roots)
		if !ok {
			return nil
		}
		if typed.SameObject(id) {
			if match != nil {
				return nil
			}
			match = &candidates[i]
		}
	}
	return match
}

func pickerIdentity(path string, roots []string) (confined.FileMeta, bool) {
	root, rel, _, ok := matchCanonicalRoot(path, roots, nil)
	if !ok {
		return confined.FileMeta{}, false
	}
	// matchCanonicalRoot uses case-insensitive containment on Windows. If the
	// input spells the root differently, open that spelling and require the
	// granted directory's complete identity before looking up any children.
	actual := filepath.Clean(strings.TrimSuffix(path, filepath.FromSlash(rel)))
	var pins []pinnedRoot
	if actual != root {
		err := dataless.WithoutRecall(func() error {
			dir, err := confined.OpenDirNoFollow(root)
			if err != nil {
				return err
			}
			defer dir.Close()
			meta, err := confined.FileHandleMeta(dir)
			if err == nil {
				pins = []pinnedRoot{{path: actual, id: meta.ObjectID(), hasStat: true}}
			}
			return err
		})
		if err != nil {
			return confined.FileMeta{}, false
		}
	}
	id, _, onlineOnly, err := statConfinedRegularFile(path, []string{root}, pins)
	meta := id.meta()
	return meta, err == nil && !onlineOnly && meta.ObjectID().Valid()
}
