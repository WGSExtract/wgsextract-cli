package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

// handleNativeV1Library serves GET /v1/library directly from the workspace's native Go
// library.Service when configured, leaving Phase 1 proxy mode intact when unset.
func (s *Server) handleNativeV1Library(w http.ResponseWriter, r *http.Request, _ requestAuthInfo) bool {
	if r.URL.Path != "/v1/library" {
		return false
	}
	ws := s.snapshotWorkspace()
	lib := ws.nativeLibrary
	if lib == nil {
		return false
	}
	if r.Method != http.MethodGet {
		return false
	}
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Message: "This route does not accept a request body.",
			Code:    "bad_length",
		}, true)
		return true
	}

	includeUnlisted, herr := parseV1LibraryQuery(r)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return true
	}

	var jobEpoch uint64
	if ws.nativeJobs != nil {
		jobEpoch = ws.nativeJobs.FinishedGeneration()
	}

	snap, err := lib.Snapshot(r.Context(), library.SnapshotOptions{
		IncludeUnlisted: includeUnlisted,
		RedactRemote:    false,
		JobEpoch:        jobEpoch,
	})
	if err != nil {
		if errors.Is(err, context.Canceled) || r.Context().Err() != nil {
			return true
		}
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusInternalServerError,
			Message: "Could not scan library.",
			Code:    "internal",
		}, true)
		return true
	}

	etag := formatLibraryETag(snap.Version, includeUnlisted, false)
	writeLibraryResponse(w, r, snap, etag)
	return true
}

// handleNativeNextLibrary serves GET /api/next/library directly from the workspace's native Go
// library.Service when configured, enforcing strict remote path redaction for remote sessions.
func (s *Server) handleNativeNextLibrary(w http.ResponseWriter, r *http.Request, info requestAuthInfo) bool {
	if r.URL.Path != "/api/next/library" {
		return false
	}
	ws := s.snapshotWorkspace()
	lib := ws.nativeLibrary
	if lib == nil {
		return false
	}
	if r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Message: "This route does not accept query parameters.",
			Code:    "usage",
		}, false)
		return true
	}

	trustedDesktop := info.desktopAuthenticated && auth.IsLocalDesktopRequest(r, info.listenPort)
	redactRemote := !trustedDesktop

	var jobEpoch uint64
	if ws.nativeJobs != nil {
		jobEpoch = ws.nativeJobs.FinishedGeneration()
	}

	snap, err := lib.Snapshot(r.Context(), library.SnapshotOptions{
		IncludeUnlisted: false,
		RedactRemote:    redactRemote,
		JobEpoch:        jobEpoch,
	})
	if err != nil {
		if errors.Is(err, context.Canceled) || r.Context().Err() != nil {
			return true
		}
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusInternalServerError,
			Message: "Could not scan library.",
			Code:    "internal",
		}, false)
		return true
	}

	etag := formatLibraryETag(snap.Version, false, redactRemote)
	writeLibraryResponse(w, r, snap, etag)
	return true
}

func parseV1LibraryQuery(r *http.Request) (bool, *auth.HTTPError) {
	if r.URL.RawQuery == "" {
		return false, nil
	}
	q := r.URL.Query()
	vals, ok := q["include_unlisted"]
	if !ok || len(q) != 1 || len(vals) != 1 || vals[0] != "1" {
		return false, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Message: "Expected include_unlisted=1 or no query.",
			Code:    "usage",
		}
	}
	return true, nil
}

func formatLibraryETag(version string, includeUnlisted, redactRemote bool) string {
	switch {
	case redactRemote:
		return `"` + version + `-r"`
	case includeUnlisted:
		return `"` + version + `-u"`
	default:
		return `"` + version + `"`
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

func writeLibraryResponse(w http.ResponseWriter, r *http.Request, snap *library.Library, etag string) {
	w.Header().Set("Cache-Control", "no-store")
	if etag != "" {
		w.Header().Set("ETag", etag)
		if ifNoneMatchMatches(r.Header.Get("If-None-Match"), etag) {
			w.WriteHeader(http.StatusNotModified)
			return
		}
	}
	body, err := json.Marshal(snap)
	if err != nil {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte(`{"error":{"code":"internal","message":"Could not encode library snapshot."}}`))
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(body)
}
