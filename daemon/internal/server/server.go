package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const defaultMaxJSONBodyBytes = 1 << 20 // 1 MiB

// Config configures the Phase 1 wgsextractd HTTP bridge server.
type Config struct {
	// APIToken is the per-launch loopback token shared with Tauri (GFC_API_TOKEN).
	APIToken string
	// APITokenInjectedByLauncher omits the token meta value from served HTML when Tauri injects it directly.
	APITokenInjectedByLauncher bool
	// NextDistDir is the directory containing the built /next/ SPA assets (served via os.OpenRoot).
	NextDistDir string
	// ClassicWebDir is the directory containing Classic UI index.html and styles.css (served via os.OpenRoot).
	ClassicWebDir string
	// ClassicDistDir is the directory containing Classic UI built client assets such as web/src/client/app.js.
	ClassicDistDir string
	// UIOverride selects "next" or "classic" for "/" when both UIs are configured.
	UIOverride string
	// UpstreamURL is the optional Python job-server base URL for /v1/* and /api/next/* proxying.
	UpstreamURL *url.URL
	// NativePickerPort is Tauri's loopback native file dialog HTTP port (GFC_NATIVE_PICKER_PORT).
	NativePickerPort int
	// ConfigFilePath is the optional path to config.toml storing [remote_access] and [server] settings.
	ConfigFilePath string
	// SessionsFilePath is the optional path to remote-sessions.json for persistent sessions.
	SessionsFilePath string
	// RemotePasswordHash is an optional in-memory scrypt hash used when ConfigFilePath is empty.
	RemotePasswordHash string
	// RemotePort is an optional in-memory configured remote port when ConfigFilePath is empty.
	RemotePort int
	// ListenPort is the desktop loopback listener port (updated via SetListenPort when binding :0).
	ListenPort int
	// ExtraHostnames adds explicitly allowed Host headers to the server.
	ExtraHostnames []string
	// WildcardHost is true when the primary desktop server was explicitly bound to a wildcard address.
	WildcardHost bool
	// RemoteBindHosts overrides bind addresses for the optional remote listener (defaults to ["::", "0.0.0.0"]).
	RemoteBindHosts []string
	// DiscoverAddresses overrides machine remote address discovery (useful in tests).
	DiscoverAddresses func(extraAllowedHosts []string) (DiscoveredRemoteAddresses, error)
	// PasswordCrypto overrides scrypt hashing/verification (inject fast crypto in non-crypto tests under -race).
	PasswordCrypto *auth.PasswordCrypto
	// SessionStoreOptions optionally customizes session store clock and rate-limit settings.
	SessionStoreOptions *auth.SessionStoreOptions
	// MaxBodyBytes bounds JSON API request bodies (defaults to 1 MiB).
	MaxBodyBytes int64
	// OnShutdown is invoked asynchronously when POST /api/shutdown is authorized.
	OnShutdown func()
}

type workspaceSnapshot struct {
	upstream   *url.URL
	generation uint64
	ctx        context.Context
	cancel     context.CancelFunc
}

type requestAuthInfo struct {
	desktopAuthenticated bool
	remoteSession        *auth.SessionSummary
	config               auth.RemoteAccessConfig
	listenPort           int
	isRemoteListener     bool
}

// Server implements the Phase 1 Go HTTP bridge, dual-listener remote access,
// confined static asset serving, and upstream reverse-proxy forwarding.
type Server struct {
	cfg            Config
	nextRoot       *confined.Reader
	classicWebRoot *confined.Reader
	classicDist    *confined.Reader
	sessions       *auth.SessionStore
	crypto         auth.PasswordCrypto
	transport      *http.Transport
	pickerClient   *http.Client
	remoteListener *RemoteListener

	listenPort atomic.Int64

	remoteTransitionMu sync.Mutex
	remoteSuppressed   atomic.Bool
	inMemoryRemoteMu   sync.RWMutex
	inMemoryRemote     auth.RemoteAccessConfig

	workspaceMu sync.RWMutex
	workspace   workspaceSnapshot
}

// New constructs a Server, opens confined os.Root handles for configured UI directories,
// initializes the persistent session store, and prepares the optional remote listener.
func New(cfg Config) (*Server, error) {
	if cfg.MaxBodyBytes <= 0 {
		cfg.MaxBodyBytes = defaultMaxJSONBodyBytes
	}

	var nextRoot, classicWebRoot, classicDist *confined.Reader
	cleanupRoots := func() {
		_ = nextRoot.Close()
		_ = classicWebRoot.Close()
		_ = classicDist.Close()
	}

	if cfg.NextDistDir != "" {
		r, err := confined.OpenRoot(cfg.NextDistDir)
		if err != nil {
			cleanupRoots()
			return nil, fmt.Errorf("open next dist root: %w", err)
		}
		nextRoot = r
	}
	if cfg.ClassicWebDir != "" {
		r, err := confined.OpenRoot(cfg.ClassicWebDir)
		if err != nil {
			cleanupRoots()
			return nil, fmt.Errorf("open classic web root: %w", err)
		}
		classicWebRoot = r
	}
	if cfg.ClassicDistDir != "" {
		r, err := confined.OpenRoot(cfg.ClassicDistDir)
		if err != nil {
			cleanupRoots()
			return nil, fmt.Errorf("open classic dist root: %w", err)
		}
		classicDist = r
	}

	storeOpts := auth.SessionStoreOptions{}
	if cfg.SessionStoreOptions != nil {
		storeOpts = *cfg.SessionStoreOptions
	}
	if storeOpts.StorePath == nil && cfg.SessionsFilePath != "" {
		pathCopy := cfg.SessionsFilePath
		storeOpts.StorePath = func() string { return pathCopy }
	}
	sessions := auth.NewSessionStore(storeOpts)

	crypto := auth.DefaultPasswordCrypto()
	if cfg.PasswordCrypto != nil {
		crypto = *cfg.PasswordCrypto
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
		cfg:            cfg,
		nextRoot:       nextRoot,
		classicWebRoot: classicWebRoot,
		classicDist:    classicDist,
		sessions:       sessions,
		crypto:         crypto,
		transport:      transport,
		pickerClient: &http.Client{
			Transport: transport,
			Timeout:   5 * time.Minute, // native file dialogs wait for the user
		},
		inMemoryRemote: auth.RemoteAccessConfig{
			Enabled:      cfg.RemotePasswordHash != "",
			PasswordHash: cfg.RemotePasswordHash,
			RemotePort:   cfg.RemotePort,
		},
		workspace: workspaceSnapshot{
			upstream:   cloneURL(cfg.UpstreamURL),
			generation: 1,
			ctx:        wsCtx,
			cancel:     wsCancel,
		},
	}
	s.listenPort.Store(int64(cfg.ListenPort))
	s.remoteListener = NewRemoteListener(RemoteListenerOptions{
		GetDesktopPort:    s.ListenPort,
		Handler:           s.Handler(),
		BindHosts:         cfg.RemoteBindHosts,
		DiscoverAddresses: cfg.DiscoverAddresses,
	})
	return s, nil
}

// Close releases the remote listener, active streams, confined file handles, workspace contexts, and idle connections.
func (s *Server) Close() error {
	if s.remoteListener != nil {
		s.remoteListener.Stop()
	}
	s.sessions.DestroyActiveStreams()
	s.workspaceMu.Lock()
	if s.workspace.cancel != nil {
		s.workspace.cancel()
	}
	s.workspaceMu.Unlock()
	s.transport.CloseIdleConnections()

	var firstErr error
	for _, r := range []*confined.Reader{s.nextRoot, s.classicWebRoot, s.classicDist} {
		if err := r.Close(); err != nil && firstErr == nil {
			firstErr = err
		}
	}
	return firstErr
}

// SetListenPort updates the desktop loopback listener port once an OS-assigned (:0) listener binds.
func (s *Server) SetListenPort(port int) {
	s.listenPort.Store(int64(port))
}

// ListenPort returns the configured or bound desktop loopback listener port.
func (s *Server) ListenPort() int {
	return int(s.listenPort.Load())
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

// Handler returns the root http.Handler used by both the desktop and optional remote listeners.
func (s *Server) Handler() http.Handler {
	return http.HandlerFunc(s.serveHTTP)
}

func (s *Server) serveHTTP(w http.ResponseWriter, r *http.Request) {
	auth.ApplySecurityHeaders(w)

	pathname := r.URL.Path
	method := r.Method
	listenPort := auth.LocalPortFromRequest(r, s.ListenPort())
	remoteListenerReq := auth.IsRemoteListenerRequest(r)
	jobServerReq := auth.IsJobServerBridgePath(pathname)

	// Health endpoint requires valid Host header (preventing DNS rebinding) but no API token.
	if pathname == "/healthz" {
		if !s.hostAllowed(r, listenPort, remoteListenerReq, false) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Request host is not allowed.", Code: "bad_host"}, false)
			return
		}
		if method != http.MethodGet && method != http.MethodHead {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "Method not allowed."})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
		return
	}

	suppliedToken := r.Header.Get(auth.APITokenHeader)
	desktopAuthenticated := !remoteListenerReq && !auth.HasForwardedHeaders(r) &&
		suppliedToken != "" && auth.ValidAPIToken(suppliedToken, s.cfg.APIToken)

	trustedDesktop := auth.IsTrustedDesktopRequest(r, listenPort)
	needsRemoteConfig := !trustedDesktop || strings.HasPrefix(pathname, "/api/remote-access/")
	var remoteConfig auth.RemoteAccessConfig
	if needsRemoteConfig {
		var err error
		remoteConfig, err = s.loadRemoteAccessState()
		if err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read remote access settings.", Code: "config_read_failed"}, jobServerReq)
			return
		}
	}

	suppressedBeforeAuth := s.isRemoteAccessSuppressed()
	if needsRemoteConfig && (!remoteConfig.Enabled || remoteConfig.PasswordHash == "" || suppressedBeforeAuth) {
		s.sessions.DestroyActiveStreams()
	}

	// Exact #2647 boundary: ONLY authenticate wgse_session on non-desktop traffic
	// (remote listener, forwarded headers, or non-loopback). Direct loopback desktop
	// requests never use a port-shared wgse_session cookie for authorization except in /logout.
	var remoteSession *auth.SessionSummary
	if !desktopAuthenticated && !suppressedBeforeAuth && remoteConfig.Enabled && remoteConfig.PasswordHash != "" && auth.HasRemoteSessionCookie(r, listenPort) {
		if sess, ok := s.sessions.AuthenticateCookieHeader(r.Header.Get("Cookie"), auth.PasswordFingerprint(remoteConfig.PasswordHash)); ok {
			remoteSession = &sess
		}
	}

	suppressed := s.isRemoteAccessSuppressed()
	if needsRemoteConfig && suppressed {
		s.sessions.DestroyActiveStreams()
		remoteSession = nil
	}

	authInfo := requestAuthInfo{
		desktopAuthenticated: desktopAuthenticated,
		remoteSession:        remoteSession,
		config:               remoteConfig,
		listenPort:           listenPort,
		isRemoteListener:     remoteListenerReq,
	}

	allowPublicAuth := (method == http.MethodGet && pathname == "/api/remote-access/status") ||
		(method == http.MethodPost && (pathname == "/api/remote-access/login" || pathname == "/api/remote-access/logout"))

	hostnames := s.scopedHostnames(r, listenPort, remoteListenerReq, remoteConfig.Enabled)
	if guardErr := auth.GuardRequest(r, pathname, auth.GuardOptions{
		APIToken:               s.cfg.APIToken,
		ListenPort:             listenPort,
		Hostnames:              hostnames,
		AllowPublicAuth:        allowPublicAuth,
		RemoteSession:          remoteSession,
		RemoteAccessSuppressed: suppressed,
	}); guardErr != nil {
		writeHTTPError(w, guardErr, jobServerReq)
		return
	}

	// Track open remote-session responses (including SSE streams) so revocation/logout/disable
	// closes them immediately.
	req := r
	var releaseStream func()
	if remoteSession != nil && pathname != "/api/remote-access/logout" {
		streamCtx, streamCancel := context.WithCancel(r.Context())
		rel, ok := s.sessions.TrackStream(remoteSession.ID, streamCancel)
		if !ok {
			streamCancel()
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or invalid API token.", Code: "unauthorized"}, jobServerReq)
			return
		}
		releaseStream = func() {
			rel()
			streamCancel()
		}
		defer releaseStream()
		req = r.WithContext(streamCtx)
	}

	switch {
	case method == http.MethodGet && pathname == "/api/remote-access/status":
		s.handleRemoteStatus(w, req, authInfo)
	case method == http.MethodPost && pathname == "/api/remote-access/login":
		s.handleRemoteLogin(w, req, authInfo)
	case method == http.MethodPost && pathname == "/api/remote-access/logout":
		s.handleRemoteLogout(w, req, authInfo)
	case method == http.MethodPost && pathname == "/api/remote-access/config":
		s.handleRemoteConfig(w, req, authInfo)
	case method == http.MethodPost && pathname == "/api/remote-access/sessions/revoke":
		s.handleRemoteRevoke(w, req, authInfo)
	case method == http.MethodPost && pathname == "/api/path/pick":
		s.handlePathPick(w, req, authInfo)
	case method == http.MethodPost && pathname == "/api/shutdown":
		s.handleShutdown(w, req, authInfo)
	case jobServerReq:
		s.handleV1Proxy(w, req, authInfo)
	case isNextProxyPath(pathname):
		s.handleNextProxy(w, req, authInfo)
	case method == http.MethodGet || method == http.MethodHead:
		if s.handleAssets(w, req, authInfo, method == http.MethodHead) {
			return
		}
		if strings.HasPrefix(pathname, "/api/") {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
			return
		}
		writeNotFound(w)
	default:
		if isKnownPostRoute(pathname) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, false)
			return
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
	}
}

func isKnownPostRoute(pathname string) bool {
	switch pathname {
	case "/api/remote-access/login",
		"/api/remote-access/logout",
		"/api/remote-access/config",
		"/api/remote-access/sessions/revoke",
		"/api/path/pick",
		"/api/shutdown":
		return true
	default:
		return false
	}
}

func (s *Server) scopedHostnames(r *http.Request, listenPort int, remoteListenerReq, remoteEnabled bool) []string {
	if remoteListenerReq {
		return concatHostnames(s.remoteListener.AllowedHostnames(), s.cfg.ExtraHostnames)
	}
	if s.cfg.WildcardHost && remoteEnabled && !auth.IsLocalDesktopRequest(r, listenPort) {
		return concatHostnames(s.cfg.ExtraHostnames, s.remoteListener.AllowedHostnames())
	}
	return s.cfg.ExtraHostnames
}

func (s *Server) hostAllowed(r *http.Request, listenPort int, remoteListenerReq, remoteEnabled bool) bool {
	hostnames := s.scopedHostnames(r, listenPort, remoteListenerReq, remoteEnabled)
	allowed := auth.AllowedHosts(r, listenPort, hostnames)
	_, ok := allowed[strings.ToLower(r.Host)]
	return ok
}

func concatHostnames(a, b []string) []string {
	out := make([]string, 0, len(a)+len(b))
	out = append(out, a...)
	out = append(out, b...)
	return out
}

func cloneURL(u *url.URL) *url.URL {
	if u == nil {
		return nil
	}
	cp := *u
	return &cp
}

func writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store, max-age=0")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

func writeNotFound(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusNotFound)
	_, _ = w.Write([]byte("Not found"))
}

func writeHTTPError(w http.ResponseWriter, err error, jobServerReq bool) {
	var httpErr *auth.HTTPError
	status := http.StatusInternalServerError
	code := ""
	msg := "Internal server error."
	if errors.As(err, &httpErr) && httpErr != nil {
		status = httpErr.Status
		code = httpErr.Code
		msg = httpErr.Message
	} else if err != nil {
		msg = err.Error()
	}

	if jobServerReq {
		if code == "" {
			code = "bridge_request_failed"
		}
		writeJSON(w, status, map[string]any{
			"error": map[string]any{
				"code":    code,
				"message": msg,
			},
		})
		return
	}
	payload := map[string]any{"error": msg}
	if code != "" {
		payload["code"] = code
	}
	writeJSON(w, status, payload)
}
