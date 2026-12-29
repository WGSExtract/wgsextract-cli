package server

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

var (
	fileNavigationCookieName = policy.Default().Limits.Auth.FileNavigationCookie
	fileNavigationLifetime   = policy.Default().Limits.Auth.FileNavigationLifetimeSeconds
)

var (
	nextFileRouteRe    = regexp.MustCompile(`^/api/next/files/(?:jobs/([A-Za-z0-9-]+)/([A-Za-z0-9_-]{43})|library/([a-f0-9]{64}))/(view|download|open|reveal|save)$`)
	nextLogFileRouteRe = regexp.MustCompile(`^/api/next/files/logs/([A-Za-z0-9-]+)/(download|save)$`)
	nextPersonPhotoRe  = regexp.MustCompile(`^/api/next/people/([a-f0-9]{32}|[a-f0-9]{64})/photo$`)
	fileCookieValRe    = regexp.MustCompile(`^(\d{10})\.([A-Za-z0-9_-]{43})$`)
)

func isNextFilesRoute(pathname string) bool {
	return strings.HasPrefix(pathname, "/api/next/files/") || nextPersonPhotoRe.MatchString(pathname)
}

func (s *Server) fileGrantSignature(pathname, host string, expiry int64, remoteSessionID string) string {
	encoded, _ := json.Marshal([]any{"next-file", pathname, host, expiry, remoteSessionID})
	mac := hmac.New(sha256.New, []byte(s.cfg.APIToken))
	mac.Write(encoded)
	return base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
}

// hasFileNavigationGrant validates a signed HttpOnly wgse_file cookie scoped to a single
// view/download pathname, allowing top-level browser GET/HEAD navigation without X-GFC-Token.
func (s *Server) hasFileNavigationGrant(r *http.Request, pathname, remoteSessionID string) bool {
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		return false
	}
	validRoute := nextFileRouteRe.MatchString(pathname)
	if !validRoute && remoteSessionID == "" {
		validRoute = nextLogFileRouteRe.MatchString(pathname)
	}
	if !validRoute || (!strings.HasSuffix(pathname, "/view") && !strings.HasSuffix(pathname, "/download")) {
		return false
	}
	vals := auth.ExtractNamedCookies(auth.CookieHeaderValue(r), fileNavigationCookieName)
	if len(vals) != 1 {
		return false
	}
	m := fileCookieValRe.FindStringSubmatch(vals[0])
	if m == nil {
		return false
	}
	expires, err := strconv.ParseInt(m[1], 10, 64)
	if err != nil || expires < time.Now().Unix() {
		return false
	}
	expected := s.fileGrantSignature(pathname, r.Host, expires, remoteSessionID)
	return auth.ValidAPIToken(m[2], expected)
}

func (s *Server) writeFileNavigationGrant(w http.ResponseWriter, r *http.Request, pathname string, remoteSession *auth.SessionSummary) {
	nowSec := time.Now().Unix()
	lifetime := int64(fileNavigationLifetime)
	sessionID := ""
	if remoteSession != nil {
		sessionID = remoteSession.ID
		if exp, err := time.Parse(time.RFC3339Nano, remoteSession.ExpiresAt); err == nil {
			rem := exp.Unix() - nowSec
			if rem < 1 {
				rem = 1
			}
			if rem < lifetime {
				lifetime = rem
			}
		}
	}
	expires := nowSec + lifetime
	sig := s.fileGrantSignature(pathname, r.Host, expires, sessionID)
	http.SetCookie(w, &http.Cookie{
		Name:     fileNavigationCookieName,
		Value:    fmt.Sprintf("%d.%s", expires, sig),
		Path:     pathname,
		MaxAge:   int(lifetime),
		HttpOnly: true,
		Secure:   auth.IsHTTPSRequest(r),
		SameSite: http.SameSiteStrictMode,
	})
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

type libraryFileEntry struct {
	ID        string `json:"id"`
	Name      string `json:"name"`
	Location  string `json:"location"`
	SizeBytes *int64 `json:"size_bytes,omitempty"`
	Status    string `json:"status"`
}

type libraryPersonEntry struct {
	Removed           bool               `json:"removed"`
	CatalogUnreadable bool               `json:"catalog_unreadable,omitempty"`
	Files             []libraryFileEntry `json:"files"`
}

type librarySnapshot struct {
	People     []libraryPersonEntry `json:"people"`
	Unassigned []libraryFileEntry   `json:"unassigned"`
	Unlisted   []libraryFileEntry   `json:"unlisted,omitempty"`
}

func (s *Server) checkPlatformOnlineOnly(ctx context.Context, filePath string) (bool, error) {
	if s.cfg.IsOnlineOnlyPath != nil {
		online, err := s.cfg.IsOnlineOnlyPath(ctx, filePath)
		if err != nil {
			return true, err
		}
		return online, nil
	}
	online, err := dataless.IsOnlineOnlyPath(ctx, filePath)
	if err != nil {
		return true, err
	}
	return online, nil
}

// isOnlineOnlyArtifact checks platform cloud-offline metadata (without opening file data)
// and, when checkLibrary is true, checks the upstream library snapshot for online_only status.
func (s *Server) isOnlineOnlyArtifact(ctx context.Context, ws workspaceSnapshot, resolved string, checkLibrary bool) bool {
	if online, err := s.checkPlatformOnlineOnly(ctx, resolved); err != nil || online {
		return true
	}
	if !checkLibrary {
		return false
	}
	snapPtr, herr := s.readLibrarySnapshotWithSnapshot(ctx, ws)
	if herr != nil {
		return false
	}
	snap := *snapPtr
	matchesEntry := func(entry libraryFileEntry) bool {
		if entry.Status != "online_only" || entry.Location == "" {
			return false
		}
		if sameCanonicalPath(entry.Location, resolved) {
			return true
		}
		// Match symlinked alias or case-normalized paths without opening file data.
		var candCanon string
		if err := dataless.WithoutRecall(func() error {
			if c, err := filepath.EvalSymlinks(entry.Location); err == nil {
				candCanon = c
			}
			return nil
		}); err == nil && candCanon != "" && sameCanonicalPath(candCanon, resolved) {
			return true
		}
		return false
	}
	for _, entry := range snap.Unassigned {
		if matchesEntry(entry) {
			return true
		}
	}
	for _, entry := range snap.Unlisted {
		if matchesEntry(entry) {
			return true
		}
	}
	for _, person := range snap.People {
		for _, entry := range person.Files {
			if matchesEntry(entry) {
				return true
			}
		}
	}
	return false
}

func (s *Server) openUpstreamRawLog(ctx context.Context, ws workspaceSnapshot, jobID string, r *http.Request, save bool) (*http.Response, *auth.HTTPError) {
	if ws.upstream == nil || ws.upstreamToken == "" {
		return nil, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Job server unavailable.", Code: "upstream_unavailable"}
	}
	method := http.MethodGet
	if !save && r.Method == http.MethodHead {
		method = http.MethodHead
	}
	targetURL := url.URL{
		Scheme:   ws.upstream.Scheme,
		Host:     ws.upstream.Host,
		Path:     "/v1/jobs/" + jobID + "/log",
		RawQuery: "raw=1",
	}
	req, err := http.NewRequestWithContext(ctx, method, targetURL.String(), nil)
	if err != nil {
		return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Could not read the saved job log.", Code: "upstream_proxy_error"}
	}
	req.Header.Set("Authorization", "Bearer "+ws.upstreamToken)
	if !save {
		if rangeVal, ok := singleRangeHeader(r.Header); !ok {
			return nil, &auth.HTTPError{Status: http.StatusRequestedRangeNotSatisfiable, Message: "Multiple Range headers are not supported.", Code: "range_not_satisfiable"}
		} else if rangeVal != "" && len(rangeVal) <= 128 {
			req.Header.Set("Range", rangeVal)
		}
		if vals := r.Header.Values("If-Range"); len(vals) == 1 && len(vals[0]) <= 128 {
			req.Header.Set("If-Range", vals[0])
		}
	}

	resp, err := s.upstreamClient.Do(req)
	if err != nil {
		return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Could not read the saved job log.", Code: "upstream_proxy_error"}
	}
	status := resp.StatusCode
	ct := normalizeMediaType(resp.Header.Get("Content-Type"))
	if (status != http.StatusOK && status != http.StatusPartialContent && status != http.StatusRequestedRangeNotSatisfiable) || ct != "application/octet-stream" {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4<<10))
		_ = resp.Body.Close()
		outStatus := http.StatusBadGateway
		if status == http.StatusForbidden || status == http.StatusNotFound {
			outStatus = status
		}
		return nil, &auth.HTTPError{Status: outStatus, Message: "Could not read the saved job log."}
	}
	return resp, nil
}

func (s *Server) handleNextFiles(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	pathname := r.URL.Path
	method := r.Method
	directDesktop := auth.IsLocalDesktopRequest(r, info.listenPort)
	local := directDesktop && info.desktopAuthenticated

	// 1. /api/next/people/{personId}/photo
	if pm := nextPersonPhotoRe.FindStringSubmatch(pathname); pm != nil {
		if !isRawPathClean(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
			return
		}
		owner := s.acquireRequestWorkspace(w, false)
		if owner == nil {
			return
		}
		defer owner.Release()
		ws := owner.mustSnapshot()
		if ws.upstream == nil && ws.nativeLibrary != nil {
			switch method {
			case http.MethodGet, http.MethodHead:
				s.handleNativePersonPhotoRead(w, r, ws, ws.nativeLibrary, pm[1], local, false)
			case http.MethodPost, http.MethodPut:
				s.handleNativePersonPhotoUpload(w, r, ws, ws.nativeLibrary, pm[1], local, false)
			case http.MethodDelete:
				s.handleNativePersonPhotoDelete(w, r, ws, ws.nativeLibrary, pm[1], local, false)
			default:
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, false)
			}
			return
		}
		if method != http.MethodGet && method != http.MethodHead {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, false)
			return
		}
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "File requests do not accept a body.", Code: "bad_length"}, false)
			return
		}
		// Forward ONLY cache-busting v and allow-listed thumbnail size (64 or 256).
		q := url.Values{}
		src := r.URL.Query()
		if src.Has("v") {
			q.Set("v", src.Get("v"))
		}
		if size := src.Get("size"); size == "64" || size == "256" {
			q.Set("size", size)
		}
		headers := make(http.Header)
		for _, hdr := range []string{"If-None-Match", "If-Modified-Since"} {
			if v := r.Header.Get(hdr); v != "" && len(v) <= 256 {
				headers.Set(hdr, v)
			}
		}
		if info.remoteSession != nil && s.isRemoteAccessSuppressed() {
			writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
			return
		}
		s.forwardToUpstream(w, r, upstreamForwardSpec{
			method:              method,
			upstreamPath:        "/v1/library/people/" + pm[1] + "/photo",
			upstreamQuery:       q.Encode(),
			headers:             headers,
			jobServerErrorShape: false,
			photoRead:           true,
			workspace:           owner,
		})
		return
	}

	// 2. Match file or log artifact route
	fileMatch := nextFileRouteRe.FindStringSubmatch(pathname)
	logMatch := nextLogFileRouteRe.FindStringSubmatch(pathname)
	if (fileMatch == nil && logMatch == nil) || !isRawPathClean(r) || r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
		return
	}

	var jobID, receipt, libraryID, action, logID, logAction string
	if fileMatch != nil {
		jobID, receipt, libraryID, action = fileMatch[1], fileMatch[2], fileMatch[3], fileMatch[4]
	} else {
		logID, logAction = logMatch[1], logMatch[2]
	}

	isSave := action == "save" || logAction == "save"
	nativeAction := action == "open" || action == "reveal" || isSave
	prepare := method == http.MethodPost

	if nativeAction {
		if !local {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
			return
		}
		if !prepare {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, false)
			return
		}
	} else if logID != "" {
		if !directDesktop || (prepare && !info.desktopAuthenticated) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
			return
		}
		if !prepare && method != http.MethodGet && method != http.MethodHead {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, false)
			return
		}
	} else if !prepare && method != http.MethodGet && method != http.MethodHead {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, false)
		return
	}

	hasPicker := s.cfg.NativePickerPort > 0
	browserSave := isSave && !hasPicker
	bodyPresent := hasRequestBody(r)
	if bodyPresent && !browserSave {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "File requests do not accept a body.", Code: "bad_length"}, false)
		return
	}
	var saveDestBody map[string]any
	if bodyPresent && browserSave {
		raw, err := io.ReadAll(io.LimitReader(r.Body, s.cfg.MaxBodyBytes+1))
		if err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Could not read request body.", Code: "bad_request"}, false)
			return
		}
		if int64(len(raw)) > s.cfg.MaxBodyBytes {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Message: "Request body is too large.", Code: "too_large"}, false)
			return
		}
		parsed, herr := parseJSONObjectPreserveNumbers(raw)
		if herr != nil {
			writeHTTPError(w, herr, false)
			return
		}
		if len(parsed) > 0 {
			saveDestBody = parsed
		}
	}

	if info.remoteSession != nil && !prepare &&
		len(auth.ExtractNamedCookies(auth.CookieHeaderValue(r), fileNavigationCookieName)) > 0 &&
		!s.hasFileNavigationGrant(r, pathname, info.remoteSession.ID) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or invalid file navigation grant.", Code: "unauthorized"}, false)
		return
	}

	// Pin ONE workspace snapshot for the full file/log authorization + save/stream operation.
	owner := s.acquireRequestWorkspace(w, false)
	if owner == nil {
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	hasBackend := ws.upstream != nil && ws.upstreamToken != ""
	if logID != "" || jobID != "" {
		hasBackend = hasBackend || ws.nativeJobs != nil
	} else if libraryID != "" {
		hasBackend = hasBackend || ws.nativeLibrary != nil
	}
	if !hasBackend {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Job server unavailable.", Code: "upstream_unavailable"}, false)
		return
	}
	releaseReader := s.acquireResultReader(ws.generation)
	defer releaseReader()

	chooseSaveDestination := func(defaultName string) (destination string, handled bool, herr *auth.HTTPError) {
		if hasPicker {
			dest, cancelled, perr := s.pickSavePath(r.Context(), defaultName)
			if perr != nil {
				return "", false, perr
			}
			if cancelled {
				writeJSON(w, http.StatusOK, map[string]any{"cancelled": true})
				return "", true, nil
			}
			return dest, false, nil
		}
		if saveDestBody == nil {
			writeJSON(w, http.StatusOK, map[string]any{
				"picker":   "browse",
				"filename": artifactFilename(defaultName),
			})
			return "", true, nil
		}
		name, ok := saveDestBody["filename"].(string)
		if !ok || !isValidBrowserSaveFilename(name) {
			return "", false, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid save file name.", Code: "usage"}
		}
		folder, ferr := s.resolveBrowseSaveFolder(r.Context(), ws, saveDestBody["folder"])
		if ferr != nil {
			return "", false, ferr
		}
		return filepath.Join(folder, name), false, nil
	}

	// 3. Log file route: /api/next/files/logs/{logId}/(download|save)
	if logID != "" {
		if ws.nativeJobs != nil {
			if isSave {
				probe, _, err := ws.nativeJobs.OpenLogFile(logID)
				if err != nil {
					writeJobsError(w, err, false)
					return
				}
				if probe != nil {
					_ = probe.Close()
				}

				dest, handled, cerr := chooseSaveDestination(logID + ".log")
				if cerr != nil {
					writeHTTPError(w, cerr, false)
					return
				}
				if handled {
					return
				}
				if !s.isCurrentWorkspace(ws.generation) {
					writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, false)
					return
				}
				logFile, _, err := ws.nativeJobs.OpenLogFile(logID)
				if err != nil {
					writeJobsError(w, err, false)
					return
				}
				var reader io.Reader = bytes.NewReader(nil)
				if logFile != nil {
					defer logFile.Close()
					reader = logFile
				}
				if serr := saveArtifactStream(r.Context(), dest, reader, browserSave); serr != nil {
					writeHTTPError(w, serr, false)
					return
				}
				writeJSON(w, http.StatusOK, map[string]any{"ok": true})
				return
			}

			if prepare {
				logFile, _, err := ws.nativeJobs.OpenLogFile(logID)
				if err != nil {
					writeJobsError(w, err, false)
					return
				}
				if logFile != nil {
					_ = logFile.Close()
				}
				s.writeFileNavigationGrant(w, r, pathname, nil)
				return
			}
			if _, ok := singleRangeHeader(r.Header); !ok {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusRequestedRangeNotSatisfiable, Message: "Multiple Range headers are not supported.", Code: "range_not_satisfiable"}, false)
				return
			}
			s.serveNativeRawLog(w, r, ws.nativeJobs, logID, true, false)
			return
		}
		if isSave {
			probe, herr := s.openUpstreamRawLog(r.Context(), ws, logID, r, false)
			if herr != nil {
				writeHTTPError(w, herr, false)
				return
			}
			_ = probe.Body.Close()

			dest, handled, cerr := chooseSaveDestination(logID + ".log")
			if cerr != nil {
				writeHTTPError(w, cerr, false)
				return
			}
			if handled {
				return
			}
			if !s.isCurrentWorkspace(ws.generation) {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, false)
				return
			}
			logResp, herr := s.openUpstreamRawLog(r.Context(), ws, logID, r, true)
			if herr != nil {
				writeHTTPError(w, herr, false)
				return
			}
			defer logResp.Body.Close()
			if serr := saveArtifactStream(r.Context(), dest, logResp.Body, browserSave); serr != nil {
				writeHTTPError(w, serr, false)
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"ok": true})
			return
		}

		logResp, herr := s.openUpstreamRawLog(r.Context(), ws, logID, r, false)
		if herr != nil {
			writeHTTPError(w, herr, false)
			return
		}
		defer logResp.Body.Close()
		if prepare {
			_, _ = io.Copy(io.Discard, io.LimitReader(logResp.Body, 4<<10))
			s.writeFileNavigationGrant(w, r, pathname, nil)
			return
		}
		for _, hdr := range []string{"Accept-Ranges", "Content-Range", "Content-Length", "ETag"} {
			if v := logResp.Header.Get(hdr); v != "" {
				w.Header().Set(hdr, v)
			}
		}
		w.Header().Set("Content-Type", "application/octet-stream")
		w.Header().Set("Content-Disposition", artifactDisposition("attachment", logID+".log"))
		w.Header().Set("Cache-Control", "no-store")
		w.WriteHeader(logResp.StatusCode)
		if method == http.MethodHead {
			return
		}
		if _, err := io.Copy(w, logResp.Body); err != nil {
			panic(http.ErrAbortHandler)
		}
		return
	}

	// 4. Library or job-output file artifact route
	var fileRec *jobFileRecord
	if libraryID != "" {
		var found *libraryFileEntry
		if ws.nativeLibrary != nil {
			var jobEpoch uint64
			if ws.nativeJobs != nil {
				jobEpoch = ws.nativeJobs.FinishedGeneration()
			}
			resolved, rerr := ws.nativeLibrary.ResolveFileLocation(r.Context(), libraryID, library.SnapshotOptions{
				RedactRemote: !local,
				JobEpoch:     jobEpoch,
			})
			if rerr != nil {
				s.writeNativeLibraryError(w, r, rerr, false)
				return
			}
			if resolved != nil {
				sz := resolved.SizeBytes
				found = &libraryFileEntry{
					ID:        resolved.ID,
					Name:      resolved.Name,
					Location:  resolved.Location,
					SizeBytes: &sz,
					Status:    string(resolved.Status),
				}
			}
		} else {
			snapPtr, herr := s.readLibrarySnapshotWithSnapshot(r.Context(), ws)
			if herr != nil {
				writeHTTPError(w, herr, false)
				return
			}
			snap := *snapPtr
			for i := range snap.Unassigned {
				if snap.Unassigned[i].ID == libraryID {
					found = &snap.Unassigned[i]
					break
				}
			}
			if found == nil {
				for i := range snap.People {
					if snap.People[i].Removed || (!local && snap.People[i].CatalogUnreadable) {
						continue
					}
					for j := range snap.People[i].Files {
						if snap.People[i].Files[j].ID == libraryID {
							found = &snap.People[i].Files[j]
							break
						}
					}
					if found != nil {
						break
					}
				}
			}
		}
		if found != nil && found.Location != "" && found.Status != "being_made" {
			sum := sha256.Sum256([]byte(found.Location))
			if hex.EncodeToString(sum[:]) == libraryID {
				if found.Status == "online_only" {
					writeHTTPError(w, &auth.HTTPError{
						Status:  defaultDesktopPolicy.OnlineOnlyRefusalHTTPStatus(),
						Message: fmt.Sprintf("Make %s available on this device first.", baseFileName(found.Location)),
						Code:    defaultDesktopPolicy.OnlineOnlyRefusalCode(),
					}, false)
					return
				}
				fileRec = &jobFileRecord{
					Path:      found.Location,
					SizeBytes: found.SizeBytes,
				}
			}
		}
	} else {
		jobPtr, herr := s.readJobSnapshotWithSnapshot(r.Context(), ws, jobID, false)
		if herr != nil {
			writeHTTPError(w, herr, false)
			return
		}
		job := *jobPtr
		if job.ID == jobID && job.Status != "queued" && job.Status != "running" && job.Result != nil {
			for i := range job.Result.Outputs {
				if s.receiptFor(jobID, job.Result.Outputs[i], "output") == receipt {
					rec := job.Result.Outputs[i]
					fileRec = &rec
					break
				}
			}
		}
	}

	if fileRec == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No saved file matches this entry.", Code: "not_found"}, false)
		return
	}

	roots, herr := s.allowedPathsWithSnapshot(r.Context(), ws)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	checked := checkJobFileRecord(*fileRec, roots, false)
	switch checked.state {
	case "changed":
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The file changed. Refresh and try again.", Code: "file_changed"}, false)
		return
	case "denied":
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This file is not available in the allowed folders.", Code: "path_not_allowed"}, false)
		return
	case "available":
		// ok
	default:
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "This saved file is no longer available.", Code: "not_found"}, false)
		return
	}

	// Check cloud-offline metadata + library online_only status BEFORE native open/reveal,
	// save, or streaming (never opening or recalling file data).
	if checked.onlineOnly || s.isOnlineOnlyArtifact(r.Context(), ws, checked.resolved, libraryID == "") {
		writeHTTPError(w, &auth.HTTPError{
			Status:  defaultDesktopPolicy.OnlineOnlyRefusalHTTPStatus(),
			Message: fmt.Sprintf("Make %s available on this device first.", baseFileName(checked.resolved)),
			Code:    defaultDesktopPolicy.OnlineOnlyRefusalCode(),
		}, false)
		return
	}

	// Revealing a file only shows its folder; everything else shows its contents.
	if action != "reveal" && !savedFileMatchesReceipt(r.Context(), *fileRec, checked, roots) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The file changed. Refresh and try again.", Code: "file_changed"}, false)
		return
	}

	if isSave {
		dest, handled, cerr := chooseSaveDestination(baseFileName(fileRec.Path))
		if cerr != nil {
			writeHTTPError(w, cerr, false)
			return
		}
		if handled {
			return
		}
		if !s.isCurrentWorkspace(ws.generation) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, false)
			return
		}
		rechecked := checkJobFileRecord(*fileRec, roots, false)
		if rechecked.state != "available" || !fileIdentityEqual(rechecked.identity, checked.identity) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The saved file changed.", Code: "file_changed"}, false)
			return
		}
		// Picker may have stayed open long enough for another cloud eviction.
		if rechecked.onlineOnly || s.isOnlineOnlyArtifact(r.Context(), ws, rechecked.resolved, true) {
			writeHTTPError(w, &auth.HTTPError{
				Status:  defaultDesktopPolicy.OnlineOnlyRefusalHTTPStatus(),
				Message: fmt.Sprintf("Make %s available on this device first.", baseFileName(rechecked.resolved)),
				Code:    defaultDesktopPolicy.OnlineOnlyRefusalCode(),
			}, false)
			return
		}
		f, openID, _, err := openConfinedRegularFile(r.Context(), rechecked.resolved, roots, true, nil)
		if err != nil || !fileIdentityEqual(openID, rechecked.identity) {
			if f != nil {
				_ = f.Close()
			}
			if errors.Is(err, errFileOnlineOnly) {
				writeHTTPError(w, &auth.HTTPError{
					Status:  defaultDesktopPolicy.OnlineOnlyRefusalHTTPStatus(),
					Message: fmt.Sprintf("Make %s available on this device first.", baseFileName(rechecked.resolved)),
					Code:    defaultDesktopPolicy.OnlineOnlyRefusalCode(),
				}, false)
				return
			}
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The file changed. Refresh and try again.", Code: "file_changed"}, false)
			return
		}
		defer f.Close()

		reader := &checkedFileReader{ctx: r.Context(), f: f, expected: openID}
		if serr := saveArtifactStream(r.Context(), dest, reader, browserSave); serr != nil {
			writeHTTPError(w, serr, false)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
		return
	}

	if nativeAction {
		if action == "open" && !systemOpenableArtifact(fileRec.Path) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusUnsupportedMediaType, Message: "This file has no supported system file action.", Code: "unsupported_media_type"}, false)
			return
		}
		if err := opener.OpenPath(r.Context(), checked.resolved, action == "reveal", s.openerOptions()); err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: fmt.Sprintf("Could not open file: %v", err)}, false)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
		return
	}

	contentType := "application/octet-stream"
	if action == "view" {
		contentType = inlineArtifactType(fileRec.Path, checked.identity.Size)
		if contentType == "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusUnsupportedMediaType, Message: "Download this file instead of opening it in the browser.", Code: "unsupported_media_type"}, false)
			return
		}
	}

	if prepare {
		if info.remoteSession != nil && s.isRemoteAccessSuppressed() {
			writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
			return
		}
		s.writeFileNavigationGrant(w, r, pathname, info.remoteSession)
		return
	}

	// GET or HEAD: stream artifact via confined no-follow open + dataless.WithoutRecall
	if info.remoteSession != nil && s.isRemoteAccessSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
		return
	}
	f, openID, _, err := openConfinedRegularFile(r.Context(), checked.resolved, roots, true, nil)
	if err != nil || !fileIdentityEqual(openID, checked.identity) {
		if f != nil {
			_ = f.Close()
		}
		if errors.Is(err, errFileOnlineOnly) {
			writeHTTPError(w, &auth.HTTPError{
				Status:  defaultDesktopPolicy.OnlineOnlyRefusalHTTPStatus(),
				Message: fmt.Sprintf("Make %s available on this device first.", baseFileName(checked.resolved)),
				Code:    defaultDesktopPolicy.OnlineOnlyRefusalCode(),
			}, false)
			return
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The file changed. Refresh and try again.", Code: "file_changed"}, false)
		return
	}
	defer f.Close()

	etag := fileIdentityBase64ETag(openID)
	rangeHdr, rangeValid := singleRangeHeader(r.Header)
	if rangeValid && !singleIfRangeMatches(r.Header, etag) {
		rangeHdr = ""
	}
	bodyless := method == http.MethodHead
	var (
		start, end  int64
		partial, ok bool
	)
	if rangeValid {
		start, end, partial, ok = ParseByteRange(rangeHdr, openID.Size, bodyless, 0, 0)
	}

	w.Header().Set("Accept-Ranges", "bytes")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("ETag", etag)
	if !ok {
		w.Header().Set("Content-Range", fmt.Sprintf("bytes */%d", openID.Size))
		w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
		return
	}
	if strings.HasPrefix(contentType, "text/html") || strings.HasPrefix(contentType, "image/svg+xml") {
		w.Header().Set("Content-Security-Policy", artifactSandboxCSP)
	}
	dispAction := "attachment"
	if action == "view" {
		dispAction = "inline"
	}
	w.Header().Set("Content-Type", contentType)
	w.Header().Set("Content-Disposition", artifactDisposition(dispAction, baseFileName(fileRec.Path)))

	var length int64
	if openID.Size > 0 {
		length = end - start + 1
	}
	w.Header().Set("Content-Length", strconv.FormatInt(length, 10))
	if partial {
		w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", start, end, openID.Size))
		w.WriteHeader(http.StatusPartialContent)
	} else {
		w.WriteHeader(http.StatusOK)
	}
	if bodyless || length == 0 {
		return
	}
	var suppressedFn func() bool
	if info.remoteSession != nil {
		suppressedFn = s.isRemoteAccessSuppressed
	}
	if err := streamCheckedRange(r.Context(), w, f, openID, start, end, suppressedFn); err != nil {
		// Abort partial response on remote session revocation, suppression, file change,
		// dataless policy failure, or read/write error.
		panic(http.ErrAbortHandler)
	}
}
