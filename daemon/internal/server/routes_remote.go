package server

import (
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func (s *Server) isRemoteAccessSuppressed() bool {
	return s.sessions.IsSuppressed()
}

func (s *Server) useInMemoryRemote() bool {
	return s.cfg.ConfigFilePath == "" && (s.cfg.RemotePasswordHash != "" || s.cfg.RemotePort != 0)
}

func (s *Server) loadRemoteAccessState() (auth.RemoteAccessConfig, error) {
	if s.useInMemoryRemote() {
		s.inMemoryRemoteMu.RLock()
		defer s.inMemoryRemoteMu.RUnlock()
		return s.inMemoryRemote, nil
	}
	target, err := s.resolveActiveConfigFilePath()
	if err != nil {
		return auth.RemoteAccessConfig{}, err
	}
	if target == "" {
		s.inMemoryRemoteMu.RLock()
		defer s.inMemoryRemoteMu.RUnlock()
		return s.inMemoryRemote, nil
	}
	doc, err := s.readEffectiveConfigTOMLDoc(target)
	if err != nil {
		return auth.RemoteAccessConfig{}, err
	}
	cfg := auth.RemoteAccessConfigFromDoc(doc)
	for _, path := range []*string{&cfg.RemoteTLS.Cert, &cfg.RemoteTLS.Key} {
		if *path != "" {
			*path = expandHomePath(*path)
			if !filepath.IsAbs(*path) {
				*path = filepath.Join(filepath.Dir(target), *path)
			}
		}
	}
	return cfg, nil
}

func (s *Server) writeRemoteAccessState(enabled bool, passwordHash string) error {
	if s.useInMemoryRemote() {
		s.inMemoryRemoteMu.Lock()
		s.inMemoryRemote.Enabled = enabled
		if enabled {
			s.inMemoryRemote.PasswordHash = passwordHash
		} else {
			s.inMemoryRemote.PasswordHash = ""
		}
		s.inMemoryRemoteMu.Unlock()
		return nil
	}
	target, err := s.resolveActiveConfigFilePath()
	if err != nil {
		return err
	}
	if target != "" {
		return configSaveError(auth.WriteRemoteAccessConfig(target, enabled, passwordHash))
	}
	s.inMemoryRemoteMu.Lock()
	s.inMemoryRemote.Enabled = enabled
	if enabled {
		s.inMemoryRemote.PasswordHash = passwordHash
	} else {
		s.inMemoryRemote.PasswordHash = ""
	}
	s.inMemoryRemoteMu.Unlock()
	return nil
}

func remoteListenerOptions(cfg auth.RemoteAccessConfig, enabled bool) RemoteListenerSyncOptions {
	return RemoteListenerSyncOptions{
		Enabled:           enabled,
		ConfiguredPort:    cfg.RemotePort,
		TLS:               cfg.RemoteTLS,
		ExtraAllowedHosts: cfg.AllowedHosts,
	}
}

// SyncRemoteListenerFromConfig starts or stops the remote listener to match config.toml.
func (s *Server) SyncRemoteListenerFromConfig() (RemoteListenerStatus, error) {
	if s.cfg.CLIOnly || s.remoteListener == nil {
		return RemoteListenerStatus{Listening: false, URLs: []RemoteAccessURL{}}, nil
	}
	s.remoteTransitionMu.Lock()
	defer s.remoteTransitionMu.Unlock()
	cfg, err := s.loadRemoteAccessState()
	if err != nil {
		return RemoteListenerStatus{Listening: false, URLs: []RemoteAccessURL{}}, err
	}
	listen := cfg.Enabled && cfg.PasswordHash != "" && !s.isRemoteAccessSuppressed()
	return s.remoteListener.Sync(remoteListenerOptions(cfg, listen))
}

// RemoteListenerStatus returns the active remote listener's status snapshot.
func (s *Server) RemoteListenerStatus() RemoteListenerStatus {
	if s.cfg.CLIOnly || s.remoteListener == nil {
		return RemoteListenerStatus{Listening: false, URLs: []RemoteAccessURL{}}
	}
	cfg, _ := s.loadRemoteAccessState()
	return s.remoteListener.Status(cfg.AllowedHosts)
}

func clientRateLimitKey(r *http.Request) string {
	host := r.RemoteAddr
	if h, _, err := net.SplitHostPort(r.RemoteAddr); err == nil {
		host = h
	}
	host = strings.TrimPrefix(strings.TrimSuffix(host, "]"), "[")
	if strings.HasPrefix(strings.ToLower(host), "::ffff:") {
		host = host[7:]
	}
	if host == "" {
		return "unknown"
	}
	return host
}

func listenerResponseFields(status RemoteListenerStatus) map[string]any {
	out := map[string]any{
		"remoteListening": status.Listening,
		"remoteUrls":      status.URLs,
	}
	if status.TLS {
		out["remoteTLS"] = true
	}
	if status.ErrorCode != "" {
		out["remoteErrorCode"] = status.ErrorCode
	}
	if status.Port > 0 {
		out["remotePort"] = status.Port
	}
	if status.Error != "" {
		out["remoteError"] = status.Error
	}
	return out
}

func mergeFields(dst, src map[string]any) map[string]any {
	for k, v := range src {
		dst[k] = v
	}
	return dst
}

func decodeJSONBody(r *http.Request, maxBytes int64, dst any) *auth.HTTPError {
	data, err := io.ReadAll(io.LimitReader(r.Body, maxBytes+1))
	if err != nil {
		var netErr net.Error
		if errors.As(err, &netErr) && netErr.Timeout() {
			return &auth.HTTPError{Status: http.StatusRequestTimeout, Message: "Request body timed out.", Code: "request_timeout"}
		}
		return &auth.HTTPError{Status: http.StatusBadRequest, Message: "Could not read request body.", Code: "bad_request"}
	}
	if int64(len(data)) > maxBytes {
		return &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Message: "Request body is too large.", Code: "too_large"}
	}
	if len(strings.TrimSpace(string(data))) == 0 {
		return nil
	}
	if err := json.Unmarshal(data, dst); err != nil {
		return &auth.HTTPError{Status: http.StatusBadRequest, Message: "Request body is not valid JSON.", Code: "invalid_json"}
	}
	return nil
}

func decodeJSONBodyWithDeadline(w http.ResponseWriter, r *http.Request, maxBytes int64, timeout time.Duration, dst any) *auth.HTTPError {
	rc := http.NewResponseController(w)
	deadlineSet := timeout > 0 && rc.SetReadDeadline(time.Now().Add(timeout)) == nil
	herr := decodeJSONBody(r, maxBytes, dst)
	if herr != nil {
		// Prevent net/http from trying to drain an unread/stalled body on keep-alive before flushing the error.
		w.Header().Set("Connection", "close")
		return herr
	}
	if deadlineSet {
		_ = rc.SetReadDeadline(time.Time{})
	}
	return nil
}

func (s *Server) handleRemoteStatus(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	hostName, _ := os.Hostname()
	if info.desktopAuthenticated && auth.IsLocalDesktopRequest(r, info.listenPort) {
		sessions := []auth.SessionSummary{}
		if info.config.Enabled && info.config.PasswordHash != "" {
			sessions = s.sessions.ListSessions(auth.PasswordFingerprint(info.config.PasswordHash))
		}
		listenerStatus := s.remoteListener.Status(info.config.AllowedHosts)
		payload := map[string]any{
			"enabled":              info.config.Enabled,
			"hasPassword":          info.config.PasswordHash != "",
			"remote":               false,
			"hostName":             hostName,
			"sessions":             sessions,
			"pendingRevocations":   s.sessions.HasPendingRevocations(),
			"signOutAllNotDurable": s.sessions.HasSignOutAllNotDurable(),
			"sessionsUnreadable":   s.sessions.ActiveStoreReadError() != nil,
		}
		writeJSON(w, http.StatusOK, mergeFields(payload, listenerResponseFields(listenerStatus)))
		return
	}

	if !info.config.Enabled {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Remote access is turned off.", Code: "remote_access_disabled"}, false)
		return
	}
	if s.isRemoteAccessSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
		return
	}

	payload := map[string]any{
		"enabled":       true,
		"authenticated": info.remoteSession != nil,
		"remote":        true,
		"hostName":      hostName,
	}
	if info.remoteSession != nil {
		payload["session"] = *info.remoteSession
	}
	writeJSON(w, http.StatusOK, payload)
}

type remoteLoginRequest struct {
	Password string `json:"password"`
}

func (s *Server) handleRemoteLogin(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !info.config.Enabled || info.config.PasswordHash == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Remote access is turned off.", Code: "remote_access_disabled"}, false)
		return
	}
	if s.isRemoteAccessSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
		return
	}

	finalize, retryAfter, allowed := s.sessions.ReserveLoginAttempt(clientRateLimitKey(r))
	if !allowed {
		w.Header().Set("Retry-After", strconv.Itoa(retryAfter))
		writeJSON(w, http.StatusTooManyRequests, map[string]any{
			"error":             "Too many failed sign-in attempts. Try again later.",
			"code":              "rate_limited",
			"retryAfterSeconds": retryAfter,
		})
		return
	}
	defer finalize(auth.LoginAborted)

	var body remoteLoginRequest
	if herr := decodeJSONBodyWithDeadline(w, r, s.cfg.MaxBodyBytes, s.cfg.LoginBodyReadTimeout, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if s.isRemoteAccessSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
		return
	}

	if !s.crypto.VerifyPassword(body.Password, info.config.PasswordHash) {
		finalize(auth.LoginFailed)
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Incorrect password.", Code: "invalid_password"}, false)
		return
	}

	verifiedFingerprint := auth.PasswordFingerprint(info.config.PasswordHash)

	s.remoteTransitionMu.Lock()
	currentConfig, err := s.loadRemoteAccessState()
	if err != nil {
		s.remoteTransitionMu.Unlock()
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read remote access settings.", Code: "config_read_failed"}, false)
		return
	}
	if !currentConfig.Enabled || currentConfig.PasswordHash == "" {
		s.remoteTransitionMu.Unlock()
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Remote access is turned off.", Code: "remote_access_disabled"}, false)
		return
	}
	if s.isRemoteAccessSuppressed() {
		s.remoteTransitionMu.Unlock()
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
		return
	}
	currentFingerprint := auth.PasswordFingerprint(currentConfig.PasswordHash)
	if currentFingerprint != verifiedFingerprint {
		s.remoteTransitionMu.Unlock()
		finalize(auth.LoginFailed)
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Incorrect password.", Code: "invalid_password"}, false)
		return
	}
	https := auth.IsHTTPSRequest(r)
	sess, cookieVal, err := s.sessions.CreateSession(currentFingerprint, r.Header.Get("User-Agent"), https)
	s.remoteTransitionMu.Unlock()
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}
	finalize(auth.LoginSucceeded)

	if s.isRemoteAccessSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
		return
	}
	http.SetCookie(w, auth.BuildSessionCookie(cookieVal, https, false))
	writeJSON(w, http.StatusOK, map[string]any{
		"authenticated": true,
		"session":       sess,
	})
}

func (s *Server) handleRemoteLogout(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	// Drain optional JSON body cleanly.
	var ignored map[string]any
	if herr := decodeJSONBodyWithDeadline(w, r, s.cfg.MaxBodyBytes, s.cfg.LoginBodyReadTimeout, &ignored); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	// HTTPS browsers may also send an old HTTP cookie. Desktop-port logout
	// skips authentication (#2647), so resolve each presented name against
	// its own stored transport, never against the other transport's session.
	header := auth.CookieHeaderValue(r)
	https := auth.IsHTTPSRequest(r)
	presented := false
	for _, secure := range []bool{https, !https} {
		var err error
		if secure == https && info.remoteSession != nil {
			_, err = s.sessions.RevokeSession(info.remoteSession.ID)
		} else if auth.HasSessionCookie(header, secure) {
			fp := ""
			if info.config.PasswordHash != "" {
				fp = auth.PasswordFingerprint(info.config.PasswordHash)
			}
			err = s.sessions.RevokeFromCookieHeader(header, fp, secure)
		} else {
			continue
		}
		if err != nil {
			writeHTTPError(w, err, false)
			return
		}
		presented = true
	}
	if !presented {
		if err := s.sessions.FlushPendingRevocations(); err != nil {
			writeHTTPError(w, err, false)
			return
		}
	}

	http.SetCookie(w, auth.BuildSessionCookie("", https, true))
	if https {
		// This name was also used for Secure cookies behind TLS proxies.
		legacy := auth.BuildSessionCookie("", false, true)
		legacy.Secure = true
		http.SetCookie(w, legacy)
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

type remoteConfigRequest struct {
	Action   string `json:"action"`
	Password string `json:"password"`
}

func (s *Server) handleRemoteConfig(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer."}, false)
		return
	}
	var body remoteConfigRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	switch body.Action {
	case "disable":
		s.remoteTransitionMu.Lock()
		defer s.remoteTransitionMu.Unlock()
		if _, err := s.loadRemoteAccessState(); err != nil {
			writeHTTPError(w, err, false)
			return
		}
		if err := s.writeRemoteAccessState(false, ""); err != nil {
			writeHTTPError(w, err, false)
			return
		}
		s.sessions.SetSuppressed(false)
		s.sessions.DestroyActiveStreams()
		listenerStatus, _ := s.remoteListener.Sync(RemoteListenerSyncOptions{})
		if err := s.sessions.RevokeAll(); err != nil {
			writeHTTPError(w, err, false)
			return
		}
		writeJSON(w, http.StatusOK, mergeFields(map[string]any{
			"enabled":     false,
			"hasPassword": false,
			"sessions":    []auth.SessionSummary{},
		}, listenerResponseFields(listenerStatus)))
		return

	case "enable", "change_password":
		if err := auth.ValidateRemotePassword(body.Password); err != nil {
			writeHTTPError(w, err, false)
			return
		}
		s.remoteTransitionMu.Lock()
		defer s.remoteTransitionMu.Unlock()

		previous, err := s.loadRemoteAccessState()
		if err != nil {
			writeHTTPError(w, err, false)
			return
		}
		if body.Action == "change_password" && !previous.Enabled {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "Remote access is currently turned off.", Code: "remote_access_disabled"}, false)
			return
		}
		passwordHash, err := s.crypto.HashPassword(body.Password)
		if err != nil {
			writeHTTPError(w, err, false)
			return
		}
		wroteConfig := false
		listenerStatus, opErr := s.remoteListener.syncBeforeSwitch(remoteListenerOptions(previous, true), func() error {
			if err := s.writeRemoteAccessState(true, passwordHash); err != nil {
				return err
			}
			wroteConfig = true
			return s.sessions.RevokeAll()
		})
		if opErr != nil {
			if !wroteConfig {
				writeHTTPError(w, opErr, false)
				return
			}
			// The old listener is still serving; only the config needs restoring.
			prevEnabled := previous.Enabled && previous.PasswordHash != ""
			rollbackErr := s.writeRemoteAccessState(prevEnabled, previous.PasswordHash)
			if rollbackErr != nil {
				s.sessions.SetSuppressed(true)
				_, _ = s.remoteListener.Sync(RemoteListenerSyncOptions{})
				if offErr := s.writeRemoteAccessState(false, ""); offErr != nil {
					writeHTTPError(w, &auth.HTTPError{
						Status:  http.StatusInternalServerError,
						Message: "Could not update remote access or turn it off. Turn remote access off.",
						Code:    "remote_access_rollback_failed",
					}, false)
					return
				}
				_ = s.sessions.RevokeAll()
				writeHTTPError(w, &auth.HTTPError{
					Status:  http.StatusInternalServerError,
					Message: "Could not update remote access, so it was turned off.",
					Code:    "remote_access_rolled_back_off",
				}, false)
				return
			}
			writeHTTPError(w, opErr, false)
			return
		}

		s.sessions.SetSuppressed(false)
		writeJSON(w, http.StatusOK, mergeFields(map[string]any{
			"enabled":     true,
			"hasPassword": true,
			"sessions":    []auth.SessionSummary{},
		}, listenerResponseFields(listenerStatus)))
		return

	default:
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid remote access action.", Code: "invalid_remote_access_action"}, false)
	}
}

type remoteRevokeRequest struct {
	All bool   `json:"all"`
	ID  string `json:"id"`
}

func (s *Server) handleRemoteRevoke(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer."}, false)
		return
	}
	var body remoteRevokeRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if !body.All && !auth.IsValidSessionID(body.ID) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid session ID.", Code: "invalid_session_id"}, false)
		return
	}

	s.remoteTransitionMu.Lock()
	defer s.remoteTransitionMu.Unlock()

	var err error
	if body.All {
		err = s.sessions.RevokeAll()
	} else {
		_, err = s.sessions.RevokeSession(body.ID)
	}
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}

	cfg, err := s.loadRemoteAccessState()
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		writeHTTPError(w, err, false)
		return
	}
	sessions := []auth.SessionSummary{}
	if cfg.Enabled && cfg.PasswordHash != "" {
		sessions = s.sessions.ListSessions(auth.PasswordFingerprint(cfg.PasswordHash))
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"sessions":             sessions,
		"pendingRevocations":   s.sessions.HasPendingRevocations(),
		"signOutAllNotDurable": s.sessions.HasSignOutAllNotDurable(),
		"sessionsUnreadable":   s.sessions.ActiveStoreReadError() != nil,
	})
}
