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
	"path/filepath"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

var (
	maxUpstreamJSONBytes      = policy.Default().Limits.Queries.MaxJSONBytes
	maxBrowseQueryParamLength = policy.Default().Limits.Library.MaxBrowsePathLength
)

var allowedBrowsePickerParams = map[string]struct{}{
	"root":   {},
	"path":   {},
	"picker": {},
	"files":  {},
}

func validateAllowedQueryParams(rawQuery string, allowed map[string]struct{}) (url.Values, *auth.HTTPError) {
	parsed, err := url.ParseQuery(rawQuery)
	if err != nil {
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Unexpected or repeated tool parameter.", Code: "usage"}
	}
	for key, vals := range parsed {
		if _, ok := allowed[key]; !ok || len(vals) != 1 || len(vals[0]) > maxBrowseQueryParamLength {
			return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Unexpected or repeated tool parameter.", Code: "usage"}
		}
	}
	return parsed, nil
}

func (s *Server) readUpstreamJSON(ctx context.Context, upstreamPath, upstreamQuery string, dst any) *auth.HTTPError {
	owner, leaseErr := s.acquireWorkspace()
	if leaseErr != nil {
		return workspaceUnavailable()
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	return s.readUpstreamJSONWithSnapshot(ctx, ws, upstreamPath, upstreamQuery, dst)
}

func (s *Server) readUpstreamJSONWithSnapshot(ctx context.Context, ws workspaceSnapshot, upstreamPath, upstreamQuery string, dst any) *auth.HTTPError {
	if ws.upstream == nil || ws.upstreamToken == "" {
		return &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Upstream job server unavailable.", Code: "upstream_unavailable"}
	}
	reqCtx, cancel := context.WithTimeout(ctx, s.cfg.UpstreamResponseHeaderTimeout)
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	targetURL := url.URL{
		Scheme:   ws.upstream.Scheme,
		Host:     ws.upstream.Host,
		Path:     upstreamPath,
		RawQuery: upstreamQuery,
	}
	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, targetURL.String(), nil)
	if err != nil {
		return &auth.HTTPError{Status: http.StatusBadGateway, Message: "Could not read the local job server.", Code: "upstream_proxy_error"}
	}
	req.Header.Set("Authorization", "Bearer "+ws.upstreamToken)

	resp, err := s.upstreamClient.Do(req)
	if err != nil {
		return &auth.HTTPError{Status: http.StatusBadGateway, Message: "Could not read the local job server.", Code: "upstream_proxy_error"}
	}
	defer resp.Body.Close()

	ct := normalizeMediaType(resp.Header.Get("Content-Type"))
	if resp.StatusCode != http.StatusOK || ct != "application/json" {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4<<10))
		status := http.StatusBadGateway
		if resp.StatusCode >= 400 && resp.StatusCode < 500 {
			status = resp.StatusCode
		}
		return &auth.HTTPError{Status: status, Message: "Could not read the local selection or job receipt.", Code: "upstream_proxy_error"}
	}

	data, err := io.ReadAll(io.LimitReader(resp.Body, maxUpstreamJSONBytes+1))
	if err != nil {
		return &auth.HTTPError{Status: http.StatusBadGateway, Message: "Could not read the local job server.", Code: "upstream_proxy_error"}
	}
	if int64(len(data)) > maxUpstreamJSONBytes {
		return &auth.HTTPError{Status: http.StatusBadGateway, Message: "The local job server response is too large.", Code: "upstream_proxy_error"}
	}
	if err := json.Unmarshal(data, dst); err != nil {
		return &auth.HTTPError{Status: http.StatusBadGateway, Message: "The local job server returned an invalid response.", Code: "upstream_proxy_error"}
	}
	return nil
}

func (s *Server) fetchUpstreamAllowedPaths(ctx context.Context) ([]string, *auth.HTTPError) {
	owner, leaseErr := s.acquireWorkspace()
	if leaseErr != nil {
		return nil, workspaceUnavailable()
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	return s.fetchUpstreamAllowedPathsWithSnapshot(ctx, ws)
}

func (s *Server) fetchUpstreamAllowedPathsWithSnapshot(ctx context.Context, ws workspaceSnapshot) ([]string, *auth.HTTPError) {
	var discovery struct {
		AllowedPaths []any `json:"allowed_paths"`
	}
	if herr := s.readUpstreamJSONWithSnapshot(ctx, ws, "/v1", "", &discovery); herr != nil {
		return nil, herr
	}
	if discovery.AllowedPaths == nil {
		return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "The job server did not report its allowed folders.", Code: "upstream_proxy_error"}
	}
	roots := make([]string, 0, len(discovery.AllowedPaths))
	for _, raw := range discovery.AllowedPaths {
		if p, ok := raw.(string); ok && isLocalAbsolutePath(p) {
			roots = append(roots, p)
		}
	}
	return roots, nil
}

func (s *Server) allowedPathsWithSnapshot(ctx context.Context, ws workspaceSnapshot) ([]string, *auth.HTTPError) {
	if ws.nativeLibrary != nil || ws.nativeJobs != nil {
		rawRoots := s.effectiveNativeAllowedRoots(ws)
		roots := make([]string, 0, len(rawRoots))
		for _, raw := range rawRoots {
			if raw == "" {
				continue
			}
			abs, err := filepath.Abs(raw)
			if err == nil && isLocalAbsolutePath(abs) {
				roots = append(roots, filepath.Clean(abs))
			}
		}
		return roots, nil
	}
	return s.fetchUpstreamAllowedPathsWithSnapshot(ctx, ws)
}

func jobsErrToHTTPError(err error) *auth.HTTPError {
	var reqErr *jobs.RequestError
	if errors.As(err, &reqErr) && reqErr != nil {
		return &auth.HTTPError{
			Status:  reqErr.Status,
			Code:    reqErr.Code,
			Message: reqErr.Message,
		}
	}
	return &auth.HTTPError{
		Status:  http.StatusInternalServerError,
		Code:    "internal",
		Message: "Internal server error.",
	}
}

func (s *Server) readJobSnapshotWithSnapshot(ctx context.Context, ws workspaceSnapshot, jobID string, full bool) (*jobSnapshot, *auth.HTTPError) {
	if ws.nativeJobs != nil {
		snap, err := ws.nativeJobs.Get(jobID)
		if err != nil {
			return nil, jobsErrToHTTPError(err)
		}
		raw, merr := json.Marshal(snap.View(jobs.ViewOptions{
			Full:          full,
			IncludeInputs: true,
		}))
		if merr != nil {
			return nil, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not encode job snapshot.", Code: "internal"}
		}
		var job jobSnapshot
		if uerr := json.Unmarshal(raw, &job); uerr != nil {
			return nil, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not decode job snapshot.", Code: "internal"}
		}
		job.ConfigFingerprint = snap.ConfigFingerprint()
		job.ConfigMetadataFingerprint = snap.ConfigMetadataFingerprint()
		job.ConfigAllLocal = snap.ConfigAllLocal()
		job.StartedNs = snap.StartedNs()
		job.FinishedNs = snap.FinishedNs()
		return &job, nil
	}
	q := ""
	if full {
		q = "full=1"
	}
	var job jobSnapshot
	if herr := s.readUpstreamJSONWithSnapshot(ctx, ws, "/v1/jobs/"+jobID, q, &job); herr != nil {
		return nil, herr
	}
	return &job, nil
}

func (s *Server) readLibrarySnapshotWithSnapshot(ctx context.Context, ws workspaceSnapshot) (*librarySnapshot, *auth.HTTPError) {
	if ws.nativeLibrary != nil {
		var jobEpoch uint64
		if ws.nativeJobs != nil {
			jobEpoch = ws.nativeJobs.FinishedGeneration()
		}
		lib, err := ws.nativeLibrary.Snapshot(ctx, library.SnapshotOptions{
			IncludeUnlisted: true,
			JobEpoch:        jobEpoch,
		})
		if err != nil {
			var libErr *library.APIError
			if errors.As(err, &libErr) && libErr != nil {
				return nil, &auth.HTTPError{Status: libErr.Status, Code: libErr.Code, Message: libErr.Message}
			}
			return nil, &auth.HTTPError{Status: http.StatusInternalServerError, Code: "internal", Message: "Could not read the library."}
		}
		convertFile := func(f library.LibraryFile) libraryFileEntry {
			sz := f.SizeBytes
			return libraryFileEntry{
				ID:        f.ID,
				Name:      f.Name,
				Location:  f.Location,
				SizeBytes: &sz,
				Status:    string(f.Status),
			}
		}
		snap := &librarySnapshot{
			Unassigned: make([]libraryFileEntry, len(lib.Unassigned)),
			Unlisted:   make([]libraryFileEntry, len(lib.Unlisted)),
		}
		for i, f := range lib.Unassigned {
			snap.Unassigned[i] = convertFile(f)
		}
		for i, f := range lib.Unlisted {
			snap.Unlisted[i] = convertFile(f)
		}
		for _, p := range lib.People {
			files := make([]libraryFileEntry, len(p.Files))
			for i, f := range p.Files {
				files[i] = convertFile(f)
			}
			snap.People = append(snap.People, libraryPersonEntry{
				Removed:           false,
				CatalogUnreadable: p.CatalogUnreadable,
				Files:             files,
			})
		}
		return snap, nil
	}
	var snap librarySnapshot
	if herr := s.readUpstreamJSONWithSnapshot(ctx, ws, "/v1/library", "include_unlisted=1", &snap); herr != nil {
		return nil, herr
	}
	return &snap, nil
}

func resolveBrowsePathFromRoots(allowedRoots []string, rootID, rel string) (string, bool) {
	rootByID := make(map[string]string, len(allowedRoots))
	for _, root := range allowedRoots {
		sum := sha256.Sum256([]byte(root))
		rootByID[hex.EncodeToString(sum[:])] = root
	}
	root, ok := rootByID[rootID]
	if !ok {
		return "", false
	}
	var parts []string
	if rel != "" {
		parts = strings.Split(rel, "/")
	}
	for _, part := range parts {
		if part == "" || part == "." || part == ".." || strings.ContainsAny(part, "\\:\x00") {
			return "", false
		}
	}
	resolved := filepath.Join(append([]string{root}, parts...)...)
	if !pathSameOrInsideRoot(root, resolved) {
		return "", false
	}
	return resolved, true
}

type browseEntry struct {
	Root     string `json:"root"`
	Path     string `json:"path"`
	Name     string `json:"name"`
	Kind     string `json:"kind"`
	Absolute string `json:"absolute,omitempty"`
}

func (s *Server) handleV1BrowsePicker(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "The desktop job bridge is only available on loopback.", Code: "bad_host"}, true)
		return
	}
	if r.Method != http.MethodGet {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, true)
		return
	}
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
		return
	}

	q, herr := validateAllowedQueryParams(r.URL.RawQuery, allowedBrowsePickerParams)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	if q.Get("picker") != "1" || (q.Has("files") && q.Get("files") != "all") {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Unknown picker mode.", Code: "usage"}, true)
		return
	}

	rootID := q.Get("root")
	relative := q.Get("path")
	browseQ := url.Values{
		"root": {rootID},
		"path": {relative},
	}
	if q.Has("files") {
		browseQ.Set("files", "all")
	}

	owner := s.acquireRequestWorkspace(w, true)
	if owner == nil {
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	var (
		entries      []browseEntry
		truncated    bool
		allowedRoots []string
	)
	if ws.nativeLibrary != nil {
		nativeListing, err := ws.nativeLibrary.Browse(r.Context(), rootID, relative, q.Has("files"))
		if err != nil {
			s.writeNativeLibraryError(w, r, err, true)
			return
		}
		truncated = nativeListing.Truncated
		entries = make([]browseEntry, len(nativeListing.Entries))
		for i, e := range nativeListing.Entries {
			entries[i] = browseEntry{
				Root: e.Root,
				Path: e.Path,
				Name: e.Name,
				Kind: e.Kind,
			}
		}
		for _, raw := range ws.nativeLibrary.BrowseRoots() {
			if raw == "" {
				continue
			}
			if abs, err := filepath.Abs(raw); err == nil && isLocalAbsolutePath(abs) {
				allowedRoots = append(allowedRoots, filepath.Clean(abs))
			}
		}
	} else {
		var listing struct {
			Entries   []browseEntry `json:"entries"`
			Truncated bool          `json:"truncated"`
		}
		if herr := s.readUpstreamJSONWithSnapshot(r.Context(), ws, "/v1/browse", browseQ.Encode(), &listing); herr != nil {
			writeHTTPError(w, herr, true)
			return
		}
		var herr *auth.HTTPError
		allowedRoots, herr = s.fetchUpstreamAllowedPathsWithSnapshot(r.Context(), ws)
		if herr != nil {
			writeHTTPError(w, herr, true)
			return
		}
		entries = listing.Entries
		truncated = listing.Truncated
	}

	outEntries := make([]browseEntry, 0, len(entries))
	for _, entry := range entries {
		if abs, ok := resolveBrowsePathFromRoots(allowedRoots, entry.Root, entry.Path); ok {
			entry.Absolute = abs
			outEntries = append(outEntries, entry)
		}
	}

	payload := map[string]any{
		"entries":   outEntries,
		"truncated": truncated,
	}
	if rootID != "" {
		if folder, ok := resolveBrowsePathFromRoots(allowedRoots, rootID, relative); ok {
			payload["folder"] = folder
		}
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, payload)
}
