package server

import (
	"errors"
	"fmt"
	"net/http"
	"os"
	"regexp"
	"strconv"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

const (
	viewerMaxFallbackBytes    int64 = 32 << 20 // 32 MiB whole-file / open-ended / suffix limit
	viewerMaxClosedRangeBytes int64 = 64 << 20 // 64 MiB closed range limit
	viewerChunkBytes          int64 = 64 << 10 // 64 KiB streaming chunk size
)

var httpByteRangeRe = regexp.MustCompile(`^bytes=([0-9]{0,20})-([0-9]{0,20})$`)

// ParseByteRange parses a single HTTP Range header matching viewer_files.py / viewer-files.ts.
// When bodyless is true (HEAD) or maxFallback/maxClosed are <= 0, size caps are lifted.
func ParseByteRange(header string, size int64, bodyless bool, maxFallback, maxClosed int64) (start, end int64, partial, ok bool) {
	if size < 0 {
		return 0, 0, false, false
	}
	if header == "" {
		if bodyless || maxFallback <= 0 || size <= maxFallback {
			return 0, size - 1, false, true
		}
		return 0, 0, false, false
	}
	m := httpByteRangeRe.FindStringSubmatch(header)
	if m == nil || (m[1] == "" && m[2] == "") || size == 0 {
		return 0, 0, false, false
	}
	var (
		hasFirst, hasLast bool
		first, last       int64
		err               error
	)
	if m[1] != "" {
		first, err = strconv.ParseInt(m[1], 10, 64)
		if err != nil || first < 0 {
			return 0, 0, false, false
		}
		hasFirst = true
	}
	if m[2] != "" {
		last, err = strconv.ParseInt(m[2], 10, 64)
		if err != nil || last < 0 {
			return 0, 0, false, false
		}
		hasLast = true
	}

	if hasFirst {
		start = first
		if hasLast {
			end = last
			if end >= size {
				end = size - 1
			}
		} else {
			end = size - 1
		}
	} else {
		// Suffix range: bytes=-N
		if last == 0 {
			return 0, 0, false, false
		}
		start = size - last
		if start < 0 {
			start = 0
		}
		end = size - 1
	}

	if start < 0 || start > end || start >= size {
		return 0, 0, false, false
	}

	length := end - start + 1
	explicit := hasFirst && hasLast
	if !bodyless {
		limit := maxFallback
		if explicit {
			limit = maxClosed
		}
		if limit > 0 && length > limit {
			return 0, 0, false, false
		}
	}
	return start, end, true, true
}

func (s *Server) handleViewerFile(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer files are available on loopback only.", Code: "bad_host"}, true)
		return
	}
	if !s.cfg.ViewerFilesEnabled {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Viewer files are disabled.", Code: "not_found"}, true)
		return
	}
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Viewer files are read-only.", Code: "method_not_allowed"}, true)
		return
	}
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
		return
	}

	q := r.URL.Query()
	paths := q["path"]
	if len(paths) != 1 || len(q) != 1 || strings.TrimSpace(paths[0]) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Supply exactly one absolute file path.", Code: "usage"}, true)
		return
	}
	reqPath := paths[0]

	var allowedRoots []string
	var pinned []pinnedRoot
	if s.viewerRootsPinned {
		if len(s.pinnedViewerRoots) == 0 {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer path is outside allowed roots.", Code: "path_not_allowed"}, true)
			return
		}
		pinned = s.pinnedViewerRoots
	} else if len(s.pinnedViewerRoots) > 0 {
		pinned = s.pinnedViewerRoots
	} else {
		roots, err := s.fetchUpstreamAllowedPaths(r.Context())
		if err != nil {
			writeHTTPError(w, err, true)
			return
		}
		allowedRoots = roots
	}

	// Metadata-only cloud-offline check before opening file data.
	if onlineOnly, _ := s.checkPlatformOnlineOnly(r.Context(), reqPath); onlineOnly {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Message: fmt.Sprintf("Make %s available on this device first.", baseFileName(reqPath)),
			Code:    "file_online_only",
		}, true)
		return
	}

	// strictShare=true on Windows refuses active writers (ERROR_SHARING_VIOLATION -> 409)
	// so deferred last-write timestamps cannot hide concurrent edits.
	f, id, _, err := openConfinedRegularFile(r.Context(), reqPath, allowedRoots, true, pinned)
	if err != nil {
		switch {
		case errors.Is(err, errFileOnlineOnly):
			writeHTTPError(w, &auth.HTTPError{
				Status:  http.StatusConflict,
				Message: fmt.Sprintf("Make %s available on this device first.", baseFileName(reqPath)),
				Code:    "file_online_only",
			}, true)
		case errors.Is(err, errFileBusy):
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "Viewer file is busy; close writers and retry.", Code: "file_changed"}, true)
		case errors.Is(err, os.ErrNotExist):
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Viewer file does not exist.", Code: "not_found"}, true)
		case errors.Is(err, errNotRegularFile):
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer paths must be regular files.", Code: "not_regular"}, true)
		default:
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer path is outside allowed roots.", Code: "path_not_allowed"}, true)
		}
		return
	}
	defer f.Close()

	bodyless := r.Method == http.MethodHead
	etag := fileIdentityHexETag(id)
	rangeHdr, rangeValid := singleRangeHeader(r.Header)
	var (
		start, end  int64
		partial, ok bool
	)
	if rangeValid {
		start, end, partial, ok = ParseByteRange(rangeHdr, id.Size, bodyless, viewerMaxFallbackBytes, viewerMaxClosedRangeBytes)
	}

	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Accept-Ranges", "bytes")
	w.Header().Set("ETag", etag)

	if !ok {
		w.Header().Set("Content-Range", fmt.Sprintf("bytes */%d", id.Size))
		w.Header().Set("Content-Length", "0")
		w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
		return
	}

	var length int64
	if id.Size > 0 {
		length = end - start + 1
	}
	w.Header().Set("Content-Length", strconv.FormatInt(length, 10))
	if partial {
		w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", start, end, id.Size))
		w.WriteHeader(http.StatusPartialContent)
	} else {
		w.WriteHeader(http.StatusOK)
	}
	if bodyless || length == 0 {
		return
	}
	if err := streamCheckedRange(r.Context(), w, f, id, start, end, nil); err != nil {
		// Headers were already sent; force connection teardown on file change, revocation,
		// dataless policy failure, or read error so clients never accept a truncated range.
		panic(http.ErrAbortHandler)
	}
}
