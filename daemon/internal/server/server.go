package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"path"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// Config configures the PoC wgsextractd HTTP server.
type Config struct {
	// APIToken is the per-launch loopback token shared with Tauri (GFC_API_TOKEN).
	APIToken string
	// NextDistDir is the directory containing the built /next/ SPA assets (served via os.OpenRoot).
	NextDistDir string
	// UpstreamURL is the optional Python job-server base URL for /v1/* reverse proxying.
	UpstreamURL *url.URL
	// NativePickerPort is Tauri's loopback native file dialog HTTP port (GFC_NATIVE_PICKER_PORT).
	NativePickerPort int
	// RemotePasswordHash is an optional Node-compatible scrypt hash for remote-access login.
	RemotePasswordHash string
	// ListenPort is used to scope remote session cookies per port (#2647).
	ListenPort int
	// OnShutdown is invoked asynchronously when POST /api/shutdown is authorized.
	OnShutdown func()
}

type workspaceSnapshot struct {
	upstream   *url.URL
	generation uint64
	ctx        context.Context
	cancel     context.CancelFunc
}

// Server implements the Phase 0 PoC daemon HTTP surface.
type Server struct {
	cfg          Config
	nextRoot     *confined.Reader
	sessions     *auth.SessionStore
	transport    *http.Transport
	pickerClient *http.Client
	mux          *http.ServeMux

	workspaceMu sync.RWMutex
	workspace   workspaceSnapshot
}

// New constructs a Server and opens the confined os.Root for /next/ if NextDistDir is configured.
func New(cfg Config) (*Server, error) {
	var nextRoot *confined.Reader
	if cfg.NextDistDir != "" {
		r, err := confined.OpenRoot(cfg.NextDistDir)
		if err != nil {
			return nil, fmt.Errorf("open next dist root: %w", err)
		}
		nextRoot = r
	}

	transport := &http.Transport{
		Proxy: nil, // loopback/local daemon traffic must never inherit HTTP_PROXY
		DialContext: (&net.Dialer{
			Timeout:   5 * time.Second,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		ForceAttemptHTTP2:     false,
		MaxIdleConns:          64,
		MaxIdleConnsPerHost:   16,
		IdleConnTimeout:       90 * time.Second,
		ResponseHeaderTimeout: 0, // SSE streams can remain open indefinitely
	}

	wsCtx, wsCancel := context.WithCancel(context.Background())
	s := &Server{
		cfg:       cfg,
		nextRoot:  nextRoot,
		sessions:  auth.NewSessionStore(),
		transport: transport,
		pickerClient: &http.Client{
			Transport: transport,
			Timeout:   5 * time.Minute, // native file dialogs wait for the user
		},
		mux: http.NewServeMux(),
		workspace: workspaceSnapshot{
			upstream:   cloneURL(cfg.UpstreamURL),
			generation: 1,
			ctx:        wsCtx,
			cancel:     wsCancel,
		},
	}

	s.mux.HandleFunc("/healthz", s.handleHealthz)
	s.mux.HandleFunc("/next", s.handleNextRedirect)
	s.mux.HandleFunc("/next/", s.handleNextStatic)
	s.mux.HandleFunc("/api/path/pick", s.handlePathPick)
	s.mux.HandleFunc("/api/remote-access/login", s.handleRemoteLogin)
	s.mux.HandleFunc("/api/remote-access/logout", s.handleRemoteLogout)
	s.mux.HandleFunc("/api/remote-access/status", s.handleRemoteStatus)
	s.mux.HandleFunc("/api/shutdown", s.handleShutdown)
	s.mux.HandleFunc("/v1/", s.handleV1Proxy)
	return s, nil
}

// Handler returns the root http.Handler with baseline security headers.
func (s *Server) Handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("X-Frame-Options", "DENY")
		w.Header().Set("Referrer-Policy", "no-referrer")
		s.mux.ServeHTTP(w, r)
	})
}

// Close releases confined file handles, workspace contexts, and idle connections.
func (s *Server) Close() error {
	s.workspaceMu.Lock()
	if s.workspace.cancel != nil {
		s.workspace.cancel()
	}
	s.workspaceMu.Unlock()
	s.transport.CloseIdleConnections()
	if s.nextRoot != nil {
		return s.nextRoot.Close()
	}
	return nil
}

// SetListenPort updates the cookie-scoping port once an OS-assigned (:0) listener binds.
func (s *Server) SetListenPort(port int) {
	s.cfg.ListenPort = port
}

// UpdateWorkspace atomically swaps the active upstream target and bumps the workspace
// generation. Because /v1/* SSE streams NEVER hold workspaceMu across their lifetime
// (fixing #2648), this write lock is always uncontended and completes immediately.
func (s *Server) UpdateWorkspace(newUpstream *url.URL, cancelExistingStreams bool) uint64 {
	s.workspaceMu.Lock()
	prevCancel := s.workspace.cancel
	wsCtx, wsCancel := context.WithCancel(context.Background())
	s.workspace = workspaceSnapshot{
		upstream:   cloneURL(newUpstream),
		generation: s.workspace.generation + 1,
		ctx:        wsCtx,
		cancel:     wsCancel,
	}
	gen := s.workspace.generation
	s.workspaceMu.Unlock()

	if cancelExistingStreams && prevCancel != nil {
		prevCancel()
	}
	return gen
}

func (s *Server) snapshotWorkspace() (upstream *url.URL, generation uint64, ctx context.Context) {
	s.workspaceMu.RLock()
	upstream = cloneURL(s.workspace.upstream)
	generation = s.workspace.generation
	ctx = s.workspace.ctx
	s.workspaceMu.RUnlock()
	return upstream, generation, ctx
}

func (s *Server) cookieName() string {
	return auth.SessionCookieName(s.cfg.ListenPort)
}

func (s *Server) handleHealthz(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handleNextRedirect(w http.ResponseWriter, r *http.Request) {
	http.Redirect(w, r, "/next/", http.StatusMovedPermanently)
}

func (s *Server) handleNextStatic(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	if s.nextRoot == nil {
		writeJSON(w, http.StatusNotFound, map[string]any{"error": "next UI directory not configured"})
		return
	}

	rel := strings.TrimPrefix(r.URL.Path, "/next/")
	if rel == "" {
		rel = "index.html"
	}

	// Serve the requested asset strictly through os.OpenRoot; fall back to index.html for
	// SPA client-side routes without file extensions (never for traversal or symlink escapes).
	err := s.nextRoot.ServeFile(w, r, rel)
	if err == nil {
		return
	}
	if errors.Is(err, os.ErrNotExist) && !strings.Contains(path.Base(rel), ".") && !strings.Contains(rel, "..") {
		if indexErr := s.nextRoot.ServeFile(w, r, "index.html"); indexErr == nil {
			return
		}
	}
	writeJSON(w, http.StatusNotFound, map[string]any{"error": "not found"})
}

type pathPickRequest struct {
	Kind        string `json:"kind"`
	Title       string `json:"title,omitempty"`
	DefaultPath string `json:"defaultPath,omitempty"`
	Filename    string `json:"filename,omitempty"`
	Multiple    bool   `json:"multiple,omitempty"`
}

func (s *Server) handlePathPick(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	if !auth.IsLocalDesktopRequest(r, s.cfg.APIToken) {
		writeJSON(w, http.StatusForbidden, map[string]any{"error": "desktop loopback token required"})
		return
	}
	if s.cfg.NativePickerPort <= 0 {
		writeJSON(w, http.StatusServiceUnavailable, map[string]any{"error": "native picker not configured"})
		return
	}

	var reqBody pathPickRequest
	if err := json.NewDecoder(io.LimitReader(r.Body, 64<<10)).Decode(&reqBody); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid JSON body"})
		return
	}
	kind := reqBody.Kind
	if kind == "" {
		kind = "file"
	}
	switch kind {
	case "file", "directory", "folder", "save", "bundle":
	default:
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid path picker kind"})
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
		writeJSON(w, http.StatusInternalServerError, map[string]any{"error": "failed to construct picker request"})
		return
	}
	upReq.Header.Set(auth.APITokenHeader, s.cfg.APIToken)

	resp, err := s.pickerClient.Do(upReq)
	if err != nil {
		writeJSON(w, http.StatusBadGateway, map[string]any{"error": "native picker unavailable"})
		return
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		writeJSON(w, http.StatusBadGateway, map[string]any{"error": "failed to read picker response"})
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(resp.StatusCode)
	_, _ = w.Write(body)
}

type remoteLoginRequest struct {
	Password string `json:"password"`
}

func (s *Server) handleRemoteLogin(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	if s.cfg.RemotePasswordHash == "" {
		writeJSON(w, http.StatusForbidden, map[string]any{"error": "remote access is disabled"})
		return
	}
	var body remoteLoginRequest
	if err := json.NewDecoder(io.LimitReader(r.Body, 16<<10)).Decode(&body); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid JSON body"})
		return
	}
	if !auth.VerifyRemotePassword(body.Password, s.cfg.RemotePasswordHash) {
		writeJSON(w, http.StatusUnauthorized, map[string]any{"error": "invalid password"})
		return
	}
	cookieVal, sess, err := s.sessions.Create()
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]any{"error": "session creation failed"})
		return
	}
	http.SetCookie(w, auth.BuildSessionCookie(s.cookieName(), cookieVal, r.TLS != nil, false))
	writeJSON(w, http.StatusOK, map[string]any{
		"authenticated": true,
		"sessionId":     sess.ID,
		"cookieName":    s.cookieName(),
	})
}

func (s *Server) handleRemoteLogout(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	if sess, ok := s.sessions.AuthenticateRequest(r, s.cookieName()); ok {
		s.sessions.Revoke(sess.ID)
	}
	http.SetCookie(w, auth.BuildSessionCookie(s.cookieName(), "", r.TLS != nil, true))
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handleRemoteStatus(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	if auth.IsLocalDesktopRequest(r, s.cfg.APIToken) {
		writeJSON(w, http.StatusOK, map[string]any{
			"authenticated": true,
			"mode":          "desktop",
			"remoteEnabled": s.cfg.RemotePasswordHash != "",
			"cookieName":    s.cookieName(),
		})
		return
	}
	if sess, ok := s.sessions.AuthenticateRequest(r, s.cookieName()); ok {
		writeJSON(w, http.StatusOK, map[string]any{
			"authenticated": true,
			"mode":          "remote",
			"sessionId":     sess.ID,
			"cookieName":    s.cookieName(),
		})
		return
	}
	writeJSON(w, http.StatusUnauthorized, map[string]any{
		"authenticated": false,
		"remoteEnabled": s.cfg.RemotePasswordHash != "",
		"cookieName":    s.cookieName(),
	})
}

func (s *Server) handleShutdown(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	if !auth.IsLocalDesktopRequest(r, s.cfg.APIToken) {
		writeJSON(w, http.StatusForbidden, map[string]any{"error": "desktop loopback token required"})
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

func (s *Server) handleV1Proxy(w http.ResponseWriter, r *http.Request) {
	if !auth.IsLocalDesktopRequest(r, s.cfg.APIToken) {
		writeJSON(w, http.StatusForbidden, map[string]any{"error": "desktop loopback token required"})
		return
	}

	// Snapshot workspace state under RLock and RELEASE IMMEDIATELY before proxying.
	// This prevents long-lived SSE streams (/v1/jobs/{id}/events) from ever holding
	// the workspace lock (#2648).
	upstream, _, wsCtx := s.snapshotWorkspace()
	if upstream == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]any{"error": "upstream job server unavailable"})
		return
	}

	// Tie the proxy request context to both the client connection and the workspace
	// lifetime so either client disconnect or a workspace switch cancels the stream cleanly.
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
			req.Host = upstream.Host
			req.Header.Del(auth.APITokenHeader)
			req.Header.Del("Cookie")
		},
		ErrorHandler: func(rw http.ResponseWriter, req *http.Request, err error) {
			if errors.Is(err, context.Canceled) {
				return
			}
			writeJSON(rw, http.StatusBadGateway, map[string]any{"error": "upstream proxy error"})
		},
	}

	proxy.ServeHTTP(w, r.WithContext(proxyCtx))
}

func cloneURL(u *url.URL) *url.URL {
	if u == nil {
		return nil
	}
	cp := *u
	return &cp
}

func writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}
