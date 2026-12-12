package server

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httputil"
	"net/url"
	"regexp"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

var nextJobsSubpathRe = regexp.MustCompile(`^/api/next/jobs(?:/[A-Za-z0-9-]+(?:/(?:events|outputs|relatedness|report|variants))?)?$`)

func isNextProxyPath(pathname string) bool {
	return pathname == "/api/next/library" || nextJobsSubpathRe.MatchString(pathname)
}

func (s *Server) handleV1Proxy(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "The desktop job bridge is only available on loopback.", Code: "bad_host"}, true)
		return
	}
	s.proxyToUpstream(w, r, r.URL.Path, true)
}

func (s *Server) handleNextProxy(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, false)
		return
	}
	upstreamPath := "/v1/" + strings.TrimPrefix(r.URL.Path, "/api/next/")
	s.proxyToUpstream(w, r, upstreamPath, false)
}

func (s *Server) proxyToUpstream(w http.ResponseWriter, r *http.Request, upstreamPath string, jobServerErrorShape bool) {
	// Snapshot workspace state under RLock and RELEASE IMMEDIATELY before proxying.
	// This prevents long-lived SSE streams (/v1/jobs/{id}/events or /api/next/jobs/{id}/events)
	// from ever holding the workspace lock (#2648).
	upstream, _, wsCtx := s.snapshotWorkspace()
	if upstream == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Upstream job server unavailable.", Code: "upstream_unavailable"}, jobServerErrorShape)
		return
	}

	// Tie the proxy request context to client disconnect, session revocation (via r.Context()),
	// AND workspace lifetime so any of them cancels upstream immediately with zero leaked goroutines.
	proxyCtx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stopWatch := context.AfterFunc(wsCtx, cancel)
	defer stopWatch()

	proxy := &httputil.ReverseProxy{
		Transport:     s.transport,
		FlushInterval: -1, // flush SSE chunks immediately with zero buffering
		Director: func(req *http.Request) {
			req.URL.Scheme = upstream.Scheme
			req.URL.Host = upstream.Host
			req.URL.Path = upstreamPath
			req.URL.RawPath = ""
			req.Host = upstream.Host
			req.Header.Del(auth.APITokenHeader)
			req.Header.Del("Cookie")
		},
		ErrorHandler: func(rw http.ResponseWriter, req *http.Request, err error) {
			if errors.Is(err, context.Canceled) {
				return
			}
			writeHTTPError(rw, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Upstream proxy error.", Code: "upstream_proxy_error"}, jobServerErrorShape)
		},
	}

	proxy.ServeHTTP(w, r.WithContext(proxyCtx))
}

type pathPickRequest struct {
	Kind        string `json:"kind"`
	Title       string `json:"title,omitempty"`
	DefaultPath string `json:"defaultPath,omitempty"`
	Filename    string `json:"filename,omitempty"`
	Multiple    bool   `json:"multiple,omitempty"`
}

func (s *Server) handlePathPick(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	if s.cfg.NativePickerPort <= 0 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Native picker not configured.", Code: "picker_unavailable"}, false)
		return
	}

	var reqBody pathPickRequest
	if herr := decodeJSONBody(r, 64<<10, &reqBody); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	kind := reqBody.Kind
	if kind == "" {
		kind = "file"
	}
	switch kind {
	case "file", "directory", "folder", "save", "bundle":
	default:
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid path picker kind.", Code: "invalid_picker_kind"}, false)
		return
	}

	q := url.Values{}
	q.Set("kind", kind)
	if reqBody.Title != "" {
		q.Set("title", reqBody.Title)
	}
	if reqBody.DefaultPath != "" {
		q.Set("defaultPath", reqBody.DefaultPath)
	}
	if reqBody.Filename != "" {
		q.Set("filename", reqBody.Filename)
	}
	if reqBody.Multiple {
		q.Set("multiple", "true")
	}

	pickerURL := fmt.Sprintf("http://127.0.0.1:%d/pick?%s", s.cfg.NativePickerPort, q.Encode())
	upReq, err := http.NewRequestWithContext(r.Context(), http.MethodGet, pickerURL, nil)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Failed to construct picker request."}, false)
		return
	}
	upReq.Header.Set(auth.APITokenHeader, s.cfg.APIToken)

	resp, err := s.pickerClient.Do(upReq)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Native picker unavailable.", Code: "picker_unavailable"}, false)
		return
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Failed to read picker response."}, false)
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store, max-age=0")
	w.WriteHeader(resp.StatusCode)
	_, _ = w.Write(body)
}

func (s *Server) handleShutdown(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	_, _ = io.Copy(io.Discard, io.LimitReader(r.Body, 4<<10))
	w.Header().Set("Connection", "close")
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	if flusher, ok := w.(http.Flusher); ok {
		flusher.Flush()
	}
	if s.cfg.OnShutdown != nil {
		go s.cfg.OnShutdown()
	}
}
