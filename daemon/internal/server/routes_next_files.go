package server

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
)

const (
	fileNavigationCookieName = "wgse_file"
	fileNavigationLifetime   = 3600 // seconds, matching next-files.ts
)

var (
	nextFileRouteRe   = regexp.MustCompile(`^/api/next/files/(?:jobs/([A-Za-z0-9-]+)/([A-Za-z0-9_-]{43})|library/([a-f0-9]{64}))/(view|download|open|reveal)$`)
	nextPersonPhotoRe = regexp.MustCompile(`^/api/next/people/([a-f0-9]{32}|[a-f0-9]{64})/photo$`)
	fileCookieValRe   = regexp.MustCompile(`^(\d{10})\.([A-Za-z0-9_-]{43})$`)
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
	if !nextFileRouteRe.MatchString(pathname) || (!strings.HasSuffix(pathname, "/view") && !strings.HasSuffix(pathname, "/download")) {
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

type librarySnapshot struct {
	People []struct {
		Removed bool               `json:"removed"`
		Files   []libraryFileEntry `json:"files"`
	} `json:"people"`
	Unassigned []libraryFileEntry `json:"unassigned"`
	Unlisted   []libraryFileEntry `json:"unlisted,omitempty"`
}

func (s *Server) handleNextFiles(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	pathname := r.URL.Path
	method := r.Method
	local := auth.IsLocalDesktopRequest(r, info.listenPort) && info.desktopAuthenticated

	// 1. /api/next/people/{personId}/photo
	if pm := nextPersonPhotoRe.FindStringSubmatch(pathname); pm != nil {
		if !isRawPathClean(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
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
		})
		return
	}

	// 2. /api/next/files/(jobs/{id}/{receipt}|library/{id})/(view|download|open|reveal)
	m := nextFileRouteRe.FindStringSubmatch(pathname)
	if m == nil || !isRawPathClean(r) || r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
		return
	}
	jobID, receipt, libraryID, action := m[1], m[2], m[3], m[4]
	nativeAction := action == "open" || action == "reveal"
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
	} else if !prepare && method != http.MethodGet && method != http.MethodHead {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, false)
		return
	}
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "File requests do not accept a body.", Code: "bad_length"}, false)
		return
	}
	if info.remoteSession != nil && !prepare &&
		len(auth.ExtractNamedCookies(auth.CookieHeaderValue(r), fileNavigationCookieName)) > 0 &&
		!s.hasFileNavigationGrant(r, pathname, info.remoteSession.ID) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or invalid file navigation grant.", Code: "unauthorized"}, false)
		return
	}

	var fileRec *jobFileRecord
	if libraryID != "" {
		var snap librarySnapshot
		if herr := s.readUpstreamJSON(r.Context(), "/v1/library", "include_unlisted=1", &snap); herr != nil {
			writeHTTPError(w, herr, false)
			return
		}
		var found *libraryFileEntry
		for i := range snap.Unassigned {
			if snap.Unassigned[i].ID == libraryID {
				found = &snap.Unassigned[i]
				break
			}
		}
		if found == nil {
			for i := range snap.People {
				if snap.People[i].Removed {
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
		if found != nil && found.Location != "" && found.Status != "being_made" {
			sum := sha256.Sum256([]byte(found.Location))
			if hex.EncodeToString(sum[:]) == libraryID {
				if found.Status == "online_only" {
					writeHTTPError(w, &auth.HTTPError{
						Status:  http.StatusConflict,
						Message: fmt.Sprintf("Make %s available on this device first.", baseFileName(found.Location)),
						Code:    "file_online_only",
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
		var job jobSnapshot
		if herr := s.readUpstreamJSON(r.Context(), "/v1/jobs/"+jobID, "", &job); herr != nil {
			writeHTTPError(w, herr, false)
			return
		}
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

	roots, herr := s.fetchUpstreamAllowedPaths(r.Context())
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

	// GET or HEAD: stream artifact via confined.OpenRoot + dataless.WithoutRecall
	if info.remoteSession != nil && s.isRemoteAccessSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
		return
	}
	f, openID, _, err := openConfinedRegularFile(checked.resolved, roots)
	if err != nil || !fileIdentityEqual(openID, checked.identity) {
		if f != nil {
			_ = f.Close()
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The file changed. Refresh and try again.", Code: "file_changed"}, false)
		return
	}
	defer f.Close()

	etag := fileIdentityBase64ETag(openID)
	rangeHdr := r.Header.Get("Range")
	if ifRange := r.Header.Get("If-Range"); ifRange != "" && ifRange != etag {
		rangeHdr = ""
	}
	bodyless := method == http.MethodHead
	start, end, partial, ok := ParseByteRange(rangeHdr, openID.Size, bodyless, 0, 0)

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
	if err := streamCheckedRange(w, f, openID, start, end); err != nil {
		if errors.Is(err, errFileChanged) {
			panic(http.ErrAbortHandler)
		}
	}
}
