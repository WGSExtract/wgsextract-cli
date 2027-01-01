package server

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

var (
	nativePersonIDPathRe        = regexp.MustCompile(`^/v1/library/people/([a-f0-9]{32}|[a-f0-9]{64})$`)
	nativePersonRemovePathRe    = regexp.MustCompile(`^/v1/library/people/([a-f0-9]{32}|[a-f0-9]{64})/remove$`)
	nativePersonRemovablePathRe = regexp.MustCompile(`^/v1/library/people/([a-f0-9]{32}|[a-f0-9]{64})/removable-outputs$`)
	nativePersonPrimaryPathRe   = regexp.MustCompile(`^/v1/library/people/([a-f0-9]{32}|[a-f0-9]{64})/primary$`)
	nativePersonPhotoPathRe     = regexp.MustCompile(`^/v1/library/people/([a-f0-9]{32}|[a-f0-9]{64})/photo$`)
	nativeFileVisibilityPathRe  = regexp.MustCompile(`^/v1/library/files/([a-f0-9]{64})/visibility$`)
	nativeFileOriginPathRe      = regexp.MustCompile(`^/v1/library/files/([a-f0-9]{64})/origin$`)
	nativeFilePersonPathRe      = regexp.MustCompile(`^/v1/library/files/([a-f0-9]{64})/person$`)
	nativeFileFactsPathRe       = regexp.MustCompile(`^/v1/library/files/([a-f0-9]{64})/facts$`)
)

// handleNativeV1Library serves Phase 3 native Go library scanner, mutations, verified output
// deletion, browse, and disks routes directly from the workspace's library.Service when configured,
// leaving Phase 1 proxy mode intact when unset (or for routes not yet ported).
func (s *Server) handleNativeV1Library(w http.ResponseWriter, r *http.Request, info requestAuthInfo) bool {
	owner := s.acquireRequestWorkspace(w, true)
	if owner == nil {
		return true
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	lib := ws.nativeLibrary
	if lib == nil {
		return false
	}

	pathname := r.URL.Path
	method := r.Method

	switch {
	case pathname == "/v1/library" && method == http.MethodGet:
		return s.handleNativeV1LibraryGet(w, r, ws, lib)

	case pathname == "/v1/disks" && method == http.MethodGet:
		s.handleNativeV1Disks(w, r, ws, lib)
		return true

	case pathname == "/v1/browse" && method == http.MethodGet:
		s.handleNativeV1Browse(w, r, lib)
		return true

	case pathname == "/v1/library/register" && method == http.MethodPost:
		s.handleNativeLibraryRegister(w, r, lib)
		return true

	case pathname == "/v1/library/people" && method == http.MethodPost:
		s.handleNativeLibraryCreatePerson(w, r, lib)
		return true

	case pathname == "/v1/library/files/visibility" && method == http.MethodPost:
		s.handleNativeLibraryBatchVisibility(w, r, lib)
		return true

	case pathname == "/v1/library/files/origin" && method == http.MethodPost:
		s.handleNativeLibraryBatchOrigin(w, r, lib)
		return true

	case pathname == "/v1/library/outputs/delete" && method == http.MethodPost:
		s.handleNativeLibraryDeleteOutputs(w, r, lib, true)
		return true

	case pathname == "/v1/library/scan" && method == http.MethodPost && ws.upstream == nil:
		s.handleNativeLibraryScan(w, r, owner, lib)
		return true

	case pathname == "/v1/library/import" && method == http.MethodPost && ws.upstream == nil:
		s.handleNativeLibraryImport(w, r, ws, lib)
		return true

	case pathname == "/v1/library/suggest" && method == http.MethodPost && ws.upstream == nil:
		s.handleNativeLibrarySuggest(w, r, ws, lib)
		return true

	case pathname == "/v1/library/suggest" && method == http.MethodDelete && ws.upstream == nil:
		s.handleNativeLibrarySuggestCancel(w, r)
		return true
	}

	if v1LibraryDeepScanRe.MatchString(pathname) && ws.upstream == nil {
		scanID := strings.TrimPrefix(pathname, "/v1/library/scan/")
		switch method {
		case http.MethodGet:
			s.handleNativeLibraryScanStatus(w, r, ws, scanID)
			return true
		case http.MethodDelete:
			s.handleNativeLibraryScanCancel(w, r, ws, scanID)
			return true
		}
	}

	if m := nativePersonIDPathRe.FindStringSubmatch(pathname); m != nil {
		switch method {
		case http.MethodPost:
			s.handleNativeLibraryEditPerson(w, r, lib, m[1], true)
			return true
		case http.MethodPatch:
			s.handleNativeLibraryEditPerson(w, r, lib, m[1], false)
			return true
		case http.MethodDelete:
			s.handleNativeLibraryRemovePerson(w, r, lib, m[1])
			return true
		}
	}
	if m := nativePersonPhotoPathRe.FindStringSubmatch(pathname); m != nil && ws.upstream == nil {
		switch method {
		case http.MethodGet, http.MethodHead:
			s.handleNativePersonPhotoRead(w, r, ws, lib, m[1], true, true)
			return true
		case http.MethodPost, http.MethodPut:
			s.handleNativePersonPhotoUpload(w, r, ws, lib, m[1], true, true)
			return true
		case http.MethodDelete:
			s.handleNativePersonPhotoDelete(w, r, ws, lib, m[1], true, true)
			return true
		}
	}
	if m := nativePersonRemovablePathRe.FindStringSubmatch(pathname); m != nil && method == http.MethodGet {
		s.handleNativeLibraryRemovableOutputs(w, r, lib, m[1])
		return true
	}
	if m := nativePersonRemovePathRe.FindStringSubmatch(pathname); m != nil && method == http.MethodPost {
		s.handleNativeLibraryRemovePerson(w, r, lib, m[1])
		return true
	}
	if m := nativePersonPrimaryPathRe.FindStringSubmatch(pathname); m != nil && method == http.MethodPost {
		s.handleNativeLibrarySetPrimary(w, r, lib, m[1])
		return true
	}
	if m := nativeFileVisibilityPathRe.FindStringSubmatch(pathname); m != nil && method == http.MethodPost {
		s.handleNativeLibrarySingleVisibility(w, r, lib, m[1])
		return true
	}
	if m := nativeFileOriginPathRe.FindStringSubmatch(pathname); m != nil && method == http.MethodPost {
		s.handleNativeLibrarySingleOrigin(w, r, lib, m[1])
		return true
	}
	if m := nativeFilePersonPathRe.FindStringSubmatch(pathname); m != nil && method == http.MethodPost {
		s.handleNativeLibraryMoveFilePerson(w, r, lib, m[1])
		return true
	}
	if m := nativeFileFactsPathRe.FindStringSubmatch(pathname); m != nil && method == http.MethodPost {
		s.handleNativeLibrarySetFileFacts(w, r, lib, m[1])
		return true
	}

	_ = info
	return false
}

// handleNativeNextLibraryOutputsDelete serves the desktop-only Next adapter
// POST /api/next/library/outputs/delete, refusing remote sessions fail-closed.
func (s *Server) handleNativeNextLibraryOutputsDelete(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: "Deleting outputs requires a local desktop session.",
			Code:    "library_read_only",
		}, false)
		return
	}
	owner := s.acquireRequestWorkspace(w, false)
	if owner == nil {
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	if ws.nativeLibrary == nil {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusServiceUnavailable,
			Message: "Native library service is not enabled.",
			Code:    "service_unavailable",
		}, false)
		return
	}
	s.handleNativeLibraryDeleteOutputs(w, r, ws.nativeLibrary, false)
}

func (s *Server) handleNativeV1LibraryGet(w http.ResponseWriter, r *http.Request, ws workspaceSnapshot, lib *library.Service) bool {
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Message: "This route does not accept a request body.",
			Code:    "bad_length",
		}, true)
		return true
	}

	includeUnlisted, staleOK, herr := parseV1LibraryQuery(r)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return true
	}

	var jobEpoch uint64
	if ws.nativeJobs != nil {
		jobEpoch = ws.nativeJobs.FinishedGeneration()
	}

	snap, stale, err := lib.SnapshotWithStale(r.Context(), library.SnapshotOptions{
		IncludeUnlisted: includeUnlisted,
		RedactRemote:    false,
		JobEpoch:        jobEpoch,
		CoverageLookup:  s.libraryCoverageLookup(ws),
		SexLookup:       s.librarySexLookup(ws),
		LineageLookup:   s.libraryLineageLookup(ws),
	}, staleOK)
	if err != nil {
		if errors.Is(err, context.Canceled) || r.Context().Err() != nil {
			return true
		}
		if errors.Is(err, library.ErrVisibilityPolicyUnavailable) {
			writeHTTPError(w, &auth.HTTPError{
				Status:  http.StatusServiceUnavailable,
				Message: "Library visibility metadata is currently unavailable.",
				Code:    "service_unavailable",
			}, true)
			return true
		}
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusInternalServerError,
			Message: "Could not scan library.",
			Code:    "internal",
		}, true)
		return true
	}
	if snap == nil {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusInternalServerError,
			Message: "Could not scan library.",
			Code:    "internal",
		}, true)
		return true
	}

	if runtime.GOOS == "windows" && includeUnlisted && !stale && !snap.Truncated {
		w.Header().Set("X-WGSE-Picker-Scope", s.pickerScope(ws, snap.Version))
	}
	writeLibraryResponse(w, r, snap, includeUnlisted, false, stale)
	return true
}

func (s *Server) handleNativeV1Disks(w http.ResponseWriter, r *http.Request, ws workspaceSnapshot, lib *library.Service) {
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Message: "This route does not accept a request body.",
			Code:    "bad_length",
		}, true)
		return
	}
	if r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Message: "Disk listing does not accept query parameters.",
			Code:    "usage",
		}, true)
		return
	}
	var res library.DiskReservation
	if ws.nativeJobs != nil {
		res.UnestimatedJobs = len(ws.nativeJobs.Summaries("running")) + len(ws.nativeJobs.Summaries("queued"))
	}
	disks, err := lib.ListDisks(r.Context(), res)
	if err != nil {
		s.writeNativeLibraryError(w, r, err, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, disks)
}

func (s *Server) handleNativeV1Browse(w http.ResponseWriter, r *http.Request, lib *library.Service) {
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Message: "This route does not accept a request body.",
			Code:    "bad_length",
		}, true)
		return
	}
	q, queryErr := url.ParseQuery(r.URL.RawQuery)
	if queryErr != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Invalid browse query."}, true)
		return
	}
	for key, vals := range q {
		switch key {
		case "root", "path":
			if len(vals) != 1 {
				writeHTTPError(w, &auth.HTTPError{
					Status:  http.StatusBadRequest,
					Message: "Expected one root and relative path and optional files=all.",
					Code:    "usage",
				}, true)
				return
			}
		case "files":
			if len(vals) != 1 || vals[0] != "all" {
				writeHTTPError(w, &auth.HTTPError{
					Status:  http.StatusBadRequest,
					Message: "Expected one root and relative path and optional files=all.",
					Code:    "usage",
				}, true)
				return
			}
		default:
			writeHTTPError(w, &auth.HTTPError{
				Status:  http.StatusBadRequest,
				Message: "Expected one root and relative path and optional files=all.",
				Code:    "usage",
			}, true)
			return
		}
	}
	rootID := q.Get("root")
	relPath := q.Get("path")
	allFiles := q.Has("files")

	listing, err := lib.Browse(r.Context(), rootID, relPath, allFiles)
	if err != nil {
		s.writeNativeLibraryError(w, r, err, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, listing)
}

func (s *Server) handleNativeLibraryRemovableOutputs(w http.ResponseWriter, r *http.Request, lib *library.Service, personID string) {
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Message: "This route does not accept a request body.",
			Code:    "bad_length",
		}, true)
		return
	}
	if r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Message: "Removable outputs preview does not accept query parameters.",
			Code:    "usage",
		}, true)
		return
	}
	preview, err := lib.PreviewRemovableOutputs(r.Context(), personID)
	if err != nil {
		s.writeNativeLibraryError(w, r, err, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, preview)
}

func (s *Server) handleNativeLibraryCreatePerson(w http.ResponseWriter, r *http.Request, lib *library.Service) {
	body, herr := s.readLibraryMutationJSON(r, []string{"version", "name"}, []string{"note", "relationship"})
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	version, ok := body["version"].(string)
	name, ok2 := body["name"].(string)
	if !ok || !ok2 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a library version and edit fields.", Code: "usage"}, true)
		return
	}
	note, ok := optionalStringField(body, "note")
	if !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Enter a name and a single-line note (optional).", Code: "usage"}, true)
		return
	}
	rel, ok := optionalStringField(body, "relationship")
	if !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Enter a short, single-line relationship (optional).", Code: "usage"}, true)
		return
	}
	res, err := lib.CreatePerson(r.Context(), library.CreatePersonRequest{
		Version:      version,
		Name:         name,
		Note:         note,
		Relationship: rel,
	})
	if err != nil {
		s.writeNativeLibraryError(w, r, err, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleNativeLibraryEditPerson(w http.ResponseWriter, r *http.Request, lib *library.Service, personID string, requireNote bool) {
	required := []string{"version", "name"}
	optional := []string{"relationship", "first_tested"}
	if requireNote {
		required = append(required, "note")
	} else {
		optional = append(optional, "note")
	}
	body, herr := s.readLibraryMutationJSON(r, required, optional)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	version, ok1 := body["version"].(string)
	name, ok2 := body["name"].(string)
	if !ok1 || !ok2 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a library version and edit fields.", Code: "usage"}, true)
		return
	}
	req := library.EditPersonRequest{
		Version: version,
		Name:    name,
	}
	if raw, has := body["note"]; has {
		v, ok := raw.(string)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Enter a name and a single-line note (optional).", Code: "usage"}, true)
			return
		}
		req.Note = v
		req.HasNote = true
	}
	if raw, has := body["relationship"]; has {
		v, ok := raw.(string)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Enter a short, single-line relationship (optional).", Code: "usage"}, true)
			return
		}
		req.Relationship = v
		req.HasRelationship = true
	}
	if raw, has := body["first_tested"]; has {
		v, ok := raw.(string)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Enter a short, single-line first-tested date (optional).", Code: "usage"}, true)
			return
		}
		req.FirstTested = v
		req.HasFirstTested = true
	}
	res, err := lib.EditPerson(r.Context(), personID, req)
	if err != nil {
		s.writeNativeLibraryError(w, r, err, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, res)
}

// Folder-permission changes hold jobRestartMu across both the settings
// write and publication to the service. Take locks in the same order, before
// the service's policy lock, so a removal cannot slip between those steps.
func (s *Server) withRemovalSettings(lib *library.Service, deleteOutputs bool, action func() error) error {
	if !deleteOutputs {
		return action()
	}
	s.jobRestartMu.Lock()
	defer s.jobRestartMu.Unlock()
	// Keep the registry and catalogs in place through post-unlink cleanup.
	// Never wait for a move while holding jobRestartMu. Even a failed
	// move can replace the service selected before we took these locks.
	if !s.workspaceMoveMu.TryLock() {
		return &library.APIError{Status: http.StatusConflict, Code: "workspace_move_busy", Message: "Wait for the folder move to finish, then try again."}
	}
	defer s.workspaceMoveMu.Unlock()
	if s.currentNativeLibrary() != lib {
		return &library.APIError{Status: http.StatusConflict, Code: "workspace_changed", Message: "The workspace changed. Refresh the Library and try again."}
	}
	return action()
}

func (s *Server) handleNativeLibraryRemovePerson(w http.ResponseWriter, r *http.Request, lib *library.Service, personID string) {
	body, herr := s.readLibraryMutationJSON(r, []string{"version", "confirmed"}, []string{"delete_outputs", "delete_file_ids"})
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	version, ok := body["version"].(string)
	confirmed, ok2 := body["confirmed"].(bool)
	if !ok || !ok2 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a library version and edit fields.", Code: "usage"}, true)
		return
	}
	if !confirmed {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Confirm this library change first.", Code: "usage"}, true)
		return
	}
	deleteOutputs := false
	if raw, has := body["delete_outputs"]; has {
		v, ok := raw.(bool)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "delete_outputs must be true or false.", Code: "usage"}, true)
			return
		}
		deleteOutputs = v
	}
	var deleteFileIDs []string
	if deleteOutputs {
		raw, has := body["delete_file_ids"]
		if !has {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "List the generated output IDs to delete.", Code: "usage"}, true)
			return
		}
		ids, ok := parseStringArray(raw)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a unique list of library file IDs.", Code: "usage"}, true)
			return
		}
		deleteFileIDs = ids
	} else if _, has := body["delete_file_ids"]; has {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "delete_file_ids requires delete_outputs to be true.", Code: "usage"}, true)
		return
	}

	var res *library.LibraryPersonRemoved
	err := s.withRemovalSettings(lib, deleteOutputs, func() error {
		var err error
		res, err = lib.RemovePerson(r.Context(), personID, library.RemovePersonRequest{
			Version:       version,
			Confirmed:     confirmed,
			DeleteOutputs: deleteOutputs,
			DeleteFileIDs: deleteFileIDs,
		})
		return err
	})
	if err != nil {
		var deleted []string
		if res != nil {
			deleted = res.Deleted
		}
		s.writeNativeLibraryProblem(w, r, err, true, deleted)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleNativeLibrarySetPrimary(w http.ResponseWriter, r *http.Request, lib *library.Service, personID string) {
	body, herr := s.readLibraryMutationJSON(r, []string{"version", "file_id"}, []string{"mate_file_id"})
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	version, ok1 := body["version"].(string)
	fileID, ok2 := body["file_id"].(string)
	if !ok1 || !ok2 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a library version and file ID.", Code: "usage"}, true)
		return
	}
	mateFileID, ok := optionalStringField(body, "mate_file_id")
	if !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a library file ID for mate_file_id.", Code: "usage"}, true)
		return
	}
	res, err := lib.SetPrimary(r.Context(), personID, library.SetPrimaryRequest{
		Version:    version,
		FileID:     fileID,
		MateFileID: mateFileID,
	})
	if err != nil {
		s.writeNativeLibraryError(w, r, err, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleNativeLibrarySingleVisibility(w http.ResponseWriter, r *http.Request, lib *library.Service, fileID string) {
	body, herr := s.readLibraryMutationJSON(r, []string{"version", "confirmed", "listed"}, nil)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	version, ok1 := body["version"].(string)
	confirmed, ok2 := body["confirmed"].(bool)
	listed, ok3 := body["listed"].(bool)
	if !ok1 || !ok2 || !ok3 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Choose whether to list the file.", Code: "usage"}, true)
		return
	}
	if !confirmed {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Confirm this library change first.", Code: "usage"}, true)
		return
	}
	res, err := lib.SetVisibility(r.Context(), fileID, version, confirmed, listed)
	if err != nil {
		s.writeNativeLibraryError(w, r, err, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleNativeLibraryBatchVisibility(w http.ResponseWriter, r *http.Request, lib *library.Service) {
	body, herr := s.readLibraryMutationJSON(r, []string{"version", "confirmed", "listed", "file_ids"}, nil)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	version, ok1 := body["version"].(string)
	confirmed, ok2 := body["confirmed"].(bool)
	listed, ok3 := body["listed"].(bool)
	fileIDs, ok4 := parseStringArray(body["file_ids"])
	if !ok1 || !ok2 || !ok3 || !ok4 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Choose whether to list the files.", Code: "usage"}, true)
		return
	}
	if !confirmed {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Confirm this library change first.", Code: "usage"}, true)
		return
	}
	res, err := lib.SetVisibilityBatch(r.Context(), library.SetVisibilityBatchRequest{
		Version:   version,
		Confirmed: confirmed,
		Listed:    listed,
		FileIDs:   fileIDs,
	})
	if err != nil {
		s.writeNativeLibraryError(w, r, err, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleNativeLibraryBatchOrigin(w http.ResponseWriter, r *http.Request, lib *library.Service) {
	body, herr := s.readLibraryMutationJSON(r, []string{"version", "file_ids", "origin"}, nil)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	version, ok1 := body["version"].(string)
	origin, ok2 := body["origin"].(string)
	fileIDs, ok3 := parseStringArray(body["file_ids"])
	if !ok1 || !ok2 || !ok3 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Choose lab or generated for file origin.", Code: "usage"}, true)
		return
	}
	res, err := lib.SetFileOrigins(r.Context(), library.SetFileOriginsRequest{
		Version: version,
		Origin:  library.Origin(origin),
		FileIDs: fileIDs,
	})
	if err != nil {
		s.writeNativeLibraryError(w, r, err, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleNativeLibrarySingleOrigin(w http.ResponseWriter, r *http.Request, lib *library.Service, fileID string) {
	body, herr := s.readLibraryMutationJSON(r, []string{"version", "origin"}, nil)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	version, ok1 := body["version"].(string)
	origin, ok2 := body["origin"].(string)
	if !ok1 || !ok2 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Choose lab or generated origin.", Code: "usage"}, true)
		return
	}
	res, err := lib.SetFileOrigin(r.Context(), fileID, version, library.Origin(origin))
	if err != nil {
		s.writeNativeLibraryError(w, r, err, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleNativeLibraryMoveFilePerson(w http.ResponseWriter, r *http.Request, lib *library.Service, fileID string) {
	body, herr := s.readLibraryMutationJSON(r, []string{"version"}, []string{"person_id", "name"})
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	version, ok := body["version"].(string)
	if !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a library version and destination.", Code: "usage"}, true)
		return
	}
	personID, ok1 := optionalStringField(body, "person_id")
	name, ok2 := optionalStringField(body, "name")
	if !ok1 || !ok2 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Provide either an existing person_id or a new person name.", Code: "usage"}, true)
		return
	}
	res, err := lib.MoveFilePerson(r.Context(), fileID, library.MoveFilePersonRequest{
		Version:  version,
		PersonID: personID,
		Name:     name,
	})
	if err != nil {
		s.writeNativeLibraryError(w, r, err, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleNativeLibraryRegister(w http.ResponseWriter, r *http.Request, lib *library.Service) {
	body, herr := s.readLibraryMutationJSON(r, []string{"version", "file_version", "root", "path"}, []string{"person_id", "name"})
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	version, ok1 := body["version"].(string)
	fileVersion, ok2 := body["file_version"].(string)
	root, ok3 := body["root"].(string)
	relPath, ok4 := body["path"].(string)
	if !ok1 || !ok2 || !ok3 || !ok4 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid genome selection.", Code: "usage"}, true)
		return
	}
	personID, ok5 := optionalStringField(body, "person_id")
	name, ok6 := optionalStringField(body, "name")
	if !ok5 || !ok6 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid genome selection.", Code: "usage"}, true)
		return
	}
	res, err := lib.Register(r.Context(), library.RegisterRequest{
		Version:     version,
		FileVersion: fileVersion,
		Root:        root,
		Path:        relPath,
		PersonID:    personID,
		Name:        name,
	})
	if err != nil {
		s.writeNativeLibraryError(w, r, err, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleNativeLibrarySetFileFacts(w http.ResponseWriter, r *http.Request, lib *library.Service, fileID string) {
	body, herr := s.readLibraryMutationJSON(r, []string{"version"}, []string{"sex", "platform"})
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	version, ok := body["version"].(string)
	if !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a library version and fact overrides.", Code: "usage"}, true)
		return
	}
	req := library.SetFileFactsRequest{Version: version}
	if raw, has := body["sex"]; has {
		v, ok := raw.(string)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Sex override must be a string.", Code: "usage"}, true)
			return
		}
		req.Sex = &v
	}
	if raw, has := body["platform"]; has {
		v, ok := raw.(string)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Platform override must be a string.", Code: "usage"}, true)
			return
		}
		req.Platform = &v
	}
	res, err := lib.SetFileFactOverrides(r.Context(), fileID, req)
	if err != nil {
		s.writeNativeLibraryError(w, r, err, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleNativeLibraryDeleteOutputs(w http.ResponseWriter, r *http.Request, lib *library.Service, jobServerErrorShape bool) {
	body, herr := s.readLibraryMutationJSON(r, []string{"version", "confirmed", "file_ids"}, []string{"person_id", "file_stamps"})
	if herr != nil {
		writeHTTPError(w, herr, jobServerErrorShape)
		return
	}
	version, ok1 := body["version"].(string)
	confirmed, ok2 := body["confirmed"].(bool)
	fileIDs, ok3 := parseStringArray(body["file_ids"])
	if !ok1 || !ok2 || !ok3 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected version, confirmed, and file_ids.", Code: "usage"}, jobServerErrorShape)
		return
	}
	personID, ok4 := optionalStringField(body, "person_id")
	if !ok4 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid person_id.", Code: "usage"}, jobServerErrorShape)
		return
	}
	var fileStamps map[string][5]int64
	if rawStamps, has := body["file_stamps"]; has {
		parsed, ok := parseFileStampsMap(rawStamps)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid file_stamps.", Code: "usage"}, jobServerErrorShape)
			return
		}
		fileStamps = parsed
	}
	var res *library.DeleteOutputsResult
	err := s.withRemovalSettings(lib, true, func() error {
		var err error
		res, err = lib.DeleteOutputs(r.Context(), library.DeleteOutputsRequest{
			Version:    version,
			Confirmed:  confirmed,
			FileIDs:    fileIDs,
			PersonID:   personID,
			FileStamps: fileStamps,
		})
		return err
	})
	if err != nil {
		var deleted []string
		if res != nil {
			deleted = res.Deleted
		}
		s.writeNativeLibraryProblem(w, r, err, jobServerErrorShape, deleted)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) readLibraryMutationJSON(r *http.Request, required, optional []string) (map[string]any, *auth.HTTPError) {
	if r.URL.RawQuery != "" {
		return nil, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Message: "Library edits accept a JSON body, not a query.",
			Code:    "usage",
		}
	}
	if normalizeMediaType(r.Header.Get("Content-Type")) != "application/json" {
		return nil, &auth.HTTPError{
			Status:  http.StatusUnsupportedMediaType,
			Message: "API requests must use Content-Type: application/json.",
			Code:    "unsupported_media_type",
		}
	}
	raw, err := io.ReadAll(io.LimitReader(r.Body, s.cfg.MaxBodyBytes+1))
	if err != nil {
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Could not read request body.", Code: "bad_request"}
	}
	if int64(len(raw)) > s.cfg.MaxBodyBytes {
		return nil, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Message: "Request body is too large.", Code: "too_large"}
	}
	if len(strings.TrimSpace(string(raw))) == 0 {
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a JSON object body.", Code: "usage"}
	}
	obj, herr := parseJSONObjectPreserveNumbers(raw)
	if herr != nil {
		return nil, herr
	}
	allowed := make(map[string]struct{}, len(required)+len(optional))
	for _, k := range required {
		allowed[k] = struct{}{}
		if _, exists := obj[k]; !exists {
			return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a library version and edit fields.", Code: "usage"}
		}
	}
	for _, k := range optional {
		allowed[k] = struct{}{}
	}
	for k := range obj {
		if _, ok := allowed[k]; !ok {
			return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a library version and edit fields.", Code: "usage"}
		}
	}
	return obj, nil
}

func optionalStringField(obj map[string]any, key string) (string, bool) {
	raw, exists := obj[key]
	if !exists {
		return "", true
	}
	s, ok := raw.(string)
	return s, ok
}

func parseStringArray(raw any) ([]string, bool) {
	arr, ok := raw.([]any)
	if !ok {
		return nil, false
	}
	out := make([]string, len(arr))
	for i, item := range arr {
		s, ok := item.(string)
		if !ok {
			return nil, false
		}
		out[i] = s
	}
	return out, true
}

func parseFileStampsMap(raw any) (map[string][5]int64, bool) {
	m, ok := raw.(map[string]any)
	if !ok {
		return nil, false
	}
	out := make(map[string][5]int64, len(m))
	for k, v := range m {
		arr, ok := v.([]any)
		if !ok || len(arr) != 5 {
			return nil, false
		}
		var tup [5]int64
		for i, elem := range arr {
			num, ok := elem.(json.Number)
			if !ok {
				return nil, false
			}
			val, err := num.Int64()
			if err != nil {
				return nil, false
			}
			tup[i] = val
		}
		out[k] = tup
	}
	return out, true
}

func (s *Server) writeNativeLibraryError(w http.ResponseWriter, r *http.Request, err error, jobServerErrorShape bool) {
	s.writeNativeLibraryProblem(w, r, err, jobServerErrorShape, nil)
}

func (s *Server) writeNativeLibraryProblem(w http.ResponseWriter, r *http.Request, err error, jobServerErrorShape bool, deleted []string) {
	if r.Context().Err() != nil || (len(deleted) == 0 && errors.Is(err, context.Canceled)) {
		return
	}
	if len(deleted) != 0 {
		w.Header().Set("Cache-Control", "no-store")
	}
	problem := auth.HTTPError{Status: http.StatusInternalServerError, Code: "internal", Message: "Library operation failed."}
	if ae, ok := library.AsAPIError(err); ok {
		if jobServerErrorShape && ae.Reason != "" {
			detail := map[string]any{"code": ae.Code, "message": ae.Message, "reason": ae.Reason, "path": ae.Path}
			if len(deleted) != 0 {
				detail["deleted"] = deleted
			}
			writeJSON(w, ae.Status, map[string]any{"error": detail})
			return
		}
		problem = auth.HTTPError{Status: ae.Status, Code: ae.Code, Message: ae.Message}
	} else if errors.Is(err, library.ErrVisibilityPolicyUnavailable) {
		problem = auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "service_unavailable", Message: "Library visibility metadata is currently unavailable."}
	}
	if len(deleted) == 0 {
		writeHTTPError(w, &problem, jobServerErrorShape)
		return
	}
	if jobServerErrorShape {
		writeJSON(w, problem.Status, Error{Error: ErrorDetail{Code: problem.Code, Message: problem.Message, Deleted: deleted}})
	} else {
		writeJSON(w, problem.Status, map[string]any{"code": problem.Code, "error": problem.Message, "deleted": deleted})
	}
}

// handleNativeNextLibrary serves GET /api/next/library directly from the workspace's native Go
// library.Service when configured, enforcing strict remote path redaction for remote sessions.
func (s *Server) handleNativeNextLibrary(w http.ResponseWriter, r *http.Request, info requestAuthInfo) bool {
	if r.URL.Path != "/api/next/library" {
		return false
	}
	owner := s.acquireRequestWorkspace(w, false)
	if owner == nil {
		return true
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	lib := ws.nativeLibrary
	if lib == nil {
		return false
	}
	staleOK, herr := parseNextLibraryQuery(r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return true
	}

	trustedDesktop := info.desktopAuthenticated && auth.IsLocalDesktopRequest(r, info.listenPort)
	redactRemote := !trustedDesktop

	var jobEpoch uint64
	if ws.nativeJobs != nil {
		jobEpoch = ws.nativeJobs.FinishedGeneration()
	}

	snap, stale, err := lib.SnapshotWithStale(r.Context(), library.SnapshotOptions{
		IncludeUnlisted: false,
		RedactRemote:    redactRemote,
		JobEpoch:        jobEpoch,
		CoverageLookup:  s.libraryCoverageLookup(ws),
		SexLookup:       s.librarySexLookup(ws),
		LineageLookup:   s.libraryLineageLookup(ws),
	}, staleOK)
	if err != nil {
		if errors.Is(err, context.Canceled) || r.Context().Err() != nil {
			return true
		}
		if errors.Is(err, library.ErrVisibilityPolicyUnavailable) {
			writeHTTPError(w, &auth.HTTPError{
				Status:  http.StatusServiceUnavailable,
				Message: "Library visibility metadata is currently unavailable.",
				Code:    "service_unavailable",
			}, false)
			return true
		}
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusInternalServerError,
			Message: "Could not scan library.",
			Code:    "internal",
		}, false)
		return true
	}
	if snap == nil {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusInternalServerError,
			Message: "Could not scan library.",
			Code:    "internal",
		}, false)
		return true
	}

	writeLibraryResponse(w, r, snap, false, redactRemote, stale)
	return true
}

func parseV1LibraryQuery(r *http.Request) (bool, bool, *auth.HTTPError) {
	headerStaleOK := strings.TrimSpace(r.Header.Get("X-WGSE-Library-Stale-OK")) == "1"
	if r.URL.RawQuery == "" {
		return false, headerStaleOK, nil
	}
	q, err := url.ParseQuery(r.URL.RawQuery)
	if err != nil {
		return false, false, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Message: "Expected optional include_unlisted=1 and/or stale_ok=1.",
			Code:    "usage",
		}
	}
	var includeUnlisted, staleOK bool
	staleOK = headerStaleOK
	for key, vals := range q {
		switch key {
		case "include_unlisted":
			if len(vals) != 1 || vals[0] != "1" {
				return false, false, &auth.HTTPError{
					Status:  http.StatusBadRequest,
					Message: "Expected optional include_unlisted=1 and/or stale_ok=1.",
					Code:    "usage",
				}
			}
			includeUnlisted = true
		case "stale_ok":
			if len(vals) != 1 || vals[0] != "1" {
				return false, false, &auth.HTTPError{
					Status:  http.StatusBadRequest,
					Message: "Expected optional include_unlisted=1 and/or stale_ok=1.",
					Code:    "usage",
				}
			}
			staleOK = true
		default:
			return false, false, &auth.HTTPError{
				Status:  http.StatusBadRequest,
				Message: "Expected optional include_unlisted=1 and/or stale_ok=1.",
				Code:    "usage",
			}
		}
	}
	return includeUnlisted, staleOK, nil
}

func parseNextLibraryQuery(r *http.Request) (bool, *auth.HTTPError) {
	headerStaleOK := strings.TrimSpace(r.Header.Get("X-WGSE-Library-Stale-OK")) == "1"
	if r.URL.RawQuery == "" {
		return headerStaleOK, nil
	}
	q, err := url.ParseQuery(r.URL.RawQuery)
	if err != nil {
		return false, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Message: "Expected stale_ok=1 or no query.",
			Code:    "usage",
		}
	}
	vals, ok := q["stale_ok"]
	if !ok || len(q) != 1 || len(vals) != 1 || vals[0] != "1" {
		return false, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Message: "Expected stale_ok=1 or no query.",
			Code:    "usage",
		}
	}
	return true, nil
}

// formatLibraryRepresentationETag hashes the serialized HTTP representation bytes,
// keeping the representation ETag strictly distinct from the pre-enrichment mutation Version.
func formatLibraryRepresentationETag(body []byte, includeUnlisted, redactRemote bool) string {
	sum := sha256.Sum256(body)
	tag := hex.EncodeToString(sum[:])
	switch {
	case redactRemote:
		return `"` + tag + `-r"`
	case includeUnlisted:
		return `"` + tag + `-u"`
	default:
		return `"` + tag + `"`
	}
}

func ifNoneMatchMatches(headerVal, etag string) bool {
	trimmed := strings.TrimSpace(headerVal)
	if trimmed == "" || etag == "" {
		return false
	}
	if trimmed == "*" {
		return true
	}
	for _, part := range strings.Split(trimmed, ",") {
		cand := strings.TrimSpace(part)
		cand = strings.TrimPrefix(cand, "W/")
		cand = strings.TrimSpace(cand)
		if cand == etag {
			return true
		}
	}
	return false
}

func writeLibraryResponse(w http.ResponseWriter, r *http.Request, snap *library.Library, includeUnlisted, redactRemote, stale bool) {
	w.Header().Set("Cache-Control", "no-store")
	if stale {
		w.Header().Set("X-WGSE-Library-Stale", "1")
	}
	body, err := json.Marshal(snap)
	if err != nil {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte(`{"error":{"code":"internal","message":"Could not encode library snapshot."}}`))
		return
	}
	etag := formatLibraryRepresentationETag(body, includeUnlisted, redactRemote)
	w.Header().Set("ETag", etag)
	if ifNoneMatchMatches(r.Header.Get("If-None-Match"), etag) {
		w.WriteHeader(http.StatusNotModified)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(body)
}

func parseNativePhotoReadQuery(r *http.Request, strict bool) (int, *auth.HTTPError) {
	if r.URL.RawQuery == "" {
		return 0, nil
	}
	q := r.URL.Query()
	if !strict {
		switch q.Get("size") {
		case "64":
			return 64, nil
		case "256":
			return 256, nil
		default:
			return 0, nil
		}
	}
	thumbSize := 0
	for k, vals := range q {
		switch k {
		case "v":
			if len(vals) != 1 {
				return 0, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected at most one cache-buster parameter."}
			}
		case "size":
			if len(vals) != 1 {
				return 0, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected at most one thumbnail size."}
			}
			switch vals[0] {
			case "64":
				thumbSize = 64
			case "256":
				thumbSize = 256
			default:
				return 0, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Thumbnail size must be 64 or 256."}
			}
		default:
			return 0, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected only optional cache-buster (v) and size parameters."}
		}
	}
	return thumbSize, nil
}

func isNotModifiedPhoto(r *http.Request, etag string, mtime time.Time) bool {
	if inm := r.Header.Get("If-None-Match"); inm != "" {
		return ifNoneMatchMatches(inm, etag)
	}
	if ims := strings.TrimSpace(r.Header.Get("If-Modified-Since")); ims != "" {
		if since, err := http.ParseTime(ims); err == nil {
			return mtime.Unix() <= since.Unix()
		}
	}
	return false
}

// readCheckedPhotoBytes reads all bytes of f in 64 KiB chunks under dataless.WithoutRecall,
// checking context cancellation, remote suppression, and kernel file identity on every chunk.
func readCheckedPhotoBytes(
	ctx context.Context,
	f *os.File,
	expected FileIdentity,
	isSuppressed func() bool,
) ([]byte, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if expected.Size <= 0 || expected.Size > library.MaxPhotoBytes {
		return nil, errFileChanged
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if isSuppressed != nil && isSuppressed() {
		return nil, context.Canceled
	}
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		return nil, err
	}

	out := make([]byte, 0, expected.Size)
	chunk := make([]byte, viewerChunkBytes)
	remaining := expected.Size
	for remaining > 0 {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if isSuppressed != nil && isSuppressed() {
			return nil, context.Canceled
		}
		toRead := int64(len(chunk))
		if remaining < toRead {
			toRead = remaining
		}
		var (
			n       int
			readErr error
			changed bool
		)
		scopeErr := dataless.WithoutRecall(func() error {
			n, readErr = f.Read(chunk[:toRead])
			if n > 0 {
				if curID, serr := fileHandleIdentity(f); serr != nil || !fileIdentityEqual(curID, expected) {
					changed = true
				}
			}
			return nil
		})
		if scopeErr != nil {
			return nil, scopeErr
		}
		if changed {
			return nil, errFileChanged
		}
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if isSuppressed != nil && isSuppressed() {
			return nil, context.Canceled
		}
		if n > 0 {
			out = append(out, chunk[:n]...)
			remaining -= int64(n)
		}
		if readErr != nil {
			if errors.Is(readErr, io.EOF) && remaining == 0 {
				break
			}
			return nil, readErr
		}
		if n == 0 {
			return nil, errFileChanged
		}
	}
	if int64(len(out)) != expected.Size {
		return nil, errFileChanged
	}
	return out, nil
}

func serveCheckedPhotoBytes(
	w http.ResponseWriter,
	r *http.Request,
	mediaType string,
	data []byte,
	etag string,
	mtime time.Time,
	lastModified string,
	isSuppressed func() bool,
	jobServerErrorShape bool,
) {
	if isSuppressed != nil && isSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), jobServerErrorShape)
		return
	}
	if r.Context().Err() != nil {
		return
	}
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Cache-Control", "private, no-cache")
	w.Header().Set("ETag", etag)
	w.Header().Set("Last-Modified", lastModified)
	if isNotModifiedPhoto(r, etag, mtime) {
		w.WriteHeader(http.StatusNotModified)
		return
	}
	w.Header().Set("Content-Type", mediaType)
	w.Header().Set("Content-Length", strconv.Itoa(len(data)))
	w.WriteHeader(http.StatusOK)
	if r.Method == http.MethodHead {
		return
	}

	rc := http.NewResponseController(w)
	stopCancel := context.AfterFunc(r.Context(), func() {
		_ = rc.SetWriteDeadline(time.Now())
	})
	defer stopCancel()

	for off := 0; off < len(data); {
		if r.Context().Err() != nil || (isSuppressed != nil && isSuppressed()) {
			panic(http.ErrAbortHandler)
		}
		end := off + int(viewerChunkBytes)
		if end > len(data) {
			end = len(data)
		}
		if _, werr := w.Write(data[off:end]); werr != nil {
			panic(http.ErrAbortHandler)
		}
		off = end
	}
}

func (s *Server) handleNativePersonPhotoRead(
	w http.ResponseWriter,
	r *http.Request,
	ws workspaceSnapshot,
	lib *library.Service,
	personID string,
	local bool,
	jobServerErrorShape bool,
) {
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "File requests do not accept a body.", Code: "bad_length"}, jobServerErrorShape)
		return
	}
	thumbSize, herr := parseNativePhotoReadQuery(r, jobServerErrorShape)
	if herr != nil {
		writeHTTPError(w, herr, jobServerErrorShape)
		return
	}
	var isSuppressed func() bool
	if !local {
		isSuppressed = s.isRemoteAccessSuppressed
	}
	if isSuppressed != nil && isSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), jobServerErrorShape)
		return
	}
	var jobEpoch uint64
	if ws.nativeJobs != nil {
		jobEpoch = ws.nativeJobs.FinishedGeneration()
	}
	opened, err := lib.OpenPersonPhoto(r.Context(), personID, library.SnapshotOptions{
		RedactRemote: !local,
		JobEpoch:     jobEpoch,
	})
	if err != nil {
		s.writeNativeLibraryError(w, r, err, jobServerErrorShape)
		return
	}
	defer opened.Close()

	if !library.IsAllowedPhotoMediaType(opened.Detected.MediaType) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusUnsupportedMediaType, Code: "unsupported_media_type", Message: "Unsupported photo media type."}, jobServerErrorShape)
		return
	}
	if isSuppressed != nil && isSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), jobServerErrorShape)
		return
	}

	rawETag := opened.Detected.ETag
	mtime := time.Unix(0, opened.Detected.MtimeNs).UTC()
	lastModified := mtime.Format(http.TimeFormat)
	expectedID := metaToIdentity(opened.Meta)

	if thumbSize > 0 {
		stateDir := ""
		if regPath := strings.TrimSpace(lib.RegistryPath()); regPath != "" {
			stateDir = filepath.Dir(regPath)
		}
		thumbETag := `"` + rawETag + "-t" + strconv.Itoa(thumbSize) + `"`
		if cached := library.ReadCachedPhotoThumbnail(stateDir, personID, rawETag, thumbSize); cached != nil {
			_ = opened.Close()
			serveCheckedPhotoBytes(w, r, cached.MediaType, cached.Data, thumbETag, mtime, lastModified, isSuppressed, jobServerErrorShape)
			return
		}
		if !library.ThumbnailDecodeFailed(rawETag) {
			rawBytes, rerr := readCheckedPhotoBytes(r.Context(), opened.File, expectedID, isSuppressed)
			_ = opened.Close()
			if rerr != nil {
				if isSuppressed != nil && isSuppressed() {
					writeHTTPError(w, auth.RemoteAccessSuppressedError(), jobServerErrorShape)
					return
				}
				if r.Context().Err() != nil {
					return
				}
				writeHTTPError(w, &auth.HTTPError{
					Status:  http.StatusConflict,
					Code:    "file_changed",
					Message: "Person photo changed while reading; try again.",
				}, jobServerErrorShape)
				return
			}
			thumb := library.GeneratePhotoThumbnail(rawBytes, thumbSize)
			if thumb == nil {
				library.RememberThumbnailDecodeFailure(rawETag)
				serveCheckedPhotoBytes(w, r, opened.Detected.MediaType, rawBytes, `"`+rawETag+`"`, mtime, lastModified, isSuppressed, jobServerErrorShape)
				return
			}
			if stateDir != "" && !lib.StateDirInAllowedRoots() {
				library.WriteCachedPhotoThumbnail(stateDir, personID, rawETag, thumbSize, thumb)
			}
			serveCheckedPhotoBytes(w, r, thumb.MediaType, thumb.Data, thumbETag, mtime, lastModified, isSuppressed, jobServerErrorShape)
			return
		}
	}

	etag := `"` + rawETag + `"`
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Cache-Control", "private, no-cache")
	w.Header().Set("ETag", etag)
	w.Header().Set("Last-Modified", lastModified)

	if isNotModifiedPhoto(r, etag, mtime) {
		w.WriteHeader(http.StatusNotModified)
		return
	}

	w.Header().Set("Content-Type", opened.Detected.MediaType)
	w.Header().Set("Content-Length", strconv.FormatInt(opened.Detected.SizeBytes, 10))
	w.WriteHeader(http.StatusOK)
	if r.Method == http.MethodHead {
		return
	}

	if err := streamCheckedRange(
		r.Context(),
		w,
		opened.File,
		expectedID,
		0,
		opened.Detected.SizeBytes-1,
		isSuppressed,
	); err != nil {
		panic(http.ErrAbortHandler)
	}
}

func (s *Server) handleNativePersonPhotoUpload(
	w http.ResponseWriter,
	r *http.Request,
	ws workspaceSnapshot,
	lib *library.Service,
	personID string,
	local bool,
	jobServerErrorShape bool,
) {
	if !local {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Photo edits are only available on this computer.", Code: "desktop_only"}, jobServerErrorShape)
		return
	}
	if r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This photo route does not accept query parameters.", Code: "usage"}, jobServerErrorShape)
		return
	}
	mt := normalizeMediaType(r.Header.Get("Content-Type"))
	if mt != "application/octet-stream" && !library.IsAllowedPhotoMediaType(mt) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusUnsupportedMediaType,
			Code:    "unsupported_media_type",
			Message: "Upload a JPEG, PNG, WebP, GIF, AVIF, or HEIC image.",
		}, jobServerErrorShape)
		return
	}
	data, herr := readPhotoUploadBody(r)
	if herr != nil {
		writeHTTPError(w, herr, jobServerErrorShape)
		return
	}
	avatar, err := lib.UploadPersonPhoto(r.Context(), personID, data)
	if err != nil {
		s.writeNativeLibraryError(w, r, err, jobServerErrorShape)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, library.LibraryAvatarUpdate{Avatar: avatar})
}

func (s *Server) handleNativePersonPhotoDelete(
	w http.ResponseWriter,
	r *http.Request,
	ws workspaceSnapshot,
	lib *library.Service,
	personID string,
	local bool,
	jobServerErrorShape bool,
) {
	if !local {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Photo edits are only available on this computer.", Code: "desktop_only"}, jobServerErrorShape)
		return
	}
	if r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This photo route does not accept query parameters.", Code: "usage"}, jobServerErrorShape)
		return
	}
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, jobServerErrorShape)
		return
	}
	removed, nextAvatar, err := lib.DeletePersonPhoto(r.Context(), personID)
	if err != nil {
		s.writeNativeLibraryError(w, r, err, jobServerErrorShape)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, library.LibraryAvatarRemoval{Avatar: nextAvatar, Removed: removed})
}
