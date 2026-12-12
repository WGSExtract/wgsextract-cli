package server

import (
	"net/http"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/mcp"
)

var mcpSingletonHeaders = []string{
	"Host",
	"Origin",
	"Authorization",
	"Content-Type",
	"Expect",
	mcp.HeaderSessionID,
	mcp.HeaderProtocolVersion,
}

// handleMCP enforces the exact mcp_http.py _Guard security boundary (loopback-only,
// duplicate singleton header refusal, DNS-rebinding Host allowlist, strict Origin check,
// and constant-time Authorization: Bearer token check with WWW-Authenticate) before
// delegating to the native Go MCP Streamable HTTP JSON-RPC handler.
func (s *Server) handleMCP(w http.ResponseWriter, r *http.Request, listenPort int, remoteListenerReq bool) {
	if s.mcpHandler == nil {
		if !s.hostAllowed(r, listenPort, remoteListenerReq, false) {
			writeMCPError(w, r, http.StatusForbidden, "bad_host", "Unexpected Host header.")
			return
		}
		writeMCPError(w, r, http.StatusNotFound, "not_found", "MCP endpoint is not enabled.")
		return
	}

	// MCP is strictly loopback-only: reject remote listener, forwarded proxy traffic,
	// and non-loopback peer/local addresses before evaluating credentials.
	if remoteListenerReq || auth.HasForwardedHeaders(r) || !auth.IsLoopbackRemoteAddr(r.RemoteAddr) {
		writeMCPError(w, r, http.StatusForbidden, "bad_host", "Unexpected Host header.")
		return
	}

	for _, hdr := range mcpSingletonHeaders {
		if len(r.Header.Values(hdr)) > 1 {
			writeMCPError(w, r, http.StatusBadRequest, "bad_headers", "Duplicate request headers are refused.")
			return
		}
	}

	allowedHosts := auth.AllowedHosts(r, listenPort, nil)
	hostLower := strings.ToLower(r.Host)
	if _, ok := allowedHosts[hostLower]; !ok || !auth.IsLocalDesktopRequest(r, listenPort) {
		writeMCPError(w, r, http.StatusForbidden, "bad_host", "Unexpected Host header.")
		return
	}

	if origin := r.Header.Get("Origin"); origin != "" {
		originLower := strings.ToLower(origin)
		originAllowed := false
		for host := range allowedHosts {
			if originLower == "http://"+host {
				originAllowed = true
				break
			}
		}
		if !originAllowed {
			writeMCPError(w, r, http.StatusForbidden, "bad_origin", "Cross-origin requests are refused.")
			return
		}
	}

	if !validMCPBearerToken(r.Header.Get("Authorization"), s.mcpToken) {
		w.Header().Set("WWW-Authenticate", "Bearer")
		writeMCPError(w, r, http.StatusUnauthorized, "unauthorized", "Send 'Authorization: Bearer <token>'.")
		return
	}

	s.mcpHandler.HandleHTTP(w, r)
}

func validMCPBearerToken(authHeader, expectedToken string) bool {
	if expectedToken == "" {
		return false
	}
	scheme, rest, found := strings.Cut(authHeader, " ")
	if !found || !strings.EqualFold(scheme, "bearer") {
		return false
	}
	return auth.ValidAPIToken(strings.TrimSpace(rest), expectedToken)
}

func expectsContinue(r *http.Request) bool {
	if r.ProtoMajor != 1 || r.ProtoMinor != 1 {
		return false
	}
	for _, raw := range r.Header.Values("Expect") {
		for _, part := range strings.Split(raw, ",") {
			if strings.EqualFold(strings.TrimSpace(part), "100-continue") {
				return true
			}
		}
	}
	return false
}

func writeMCPError(w http.ResponseWriter, r *http.Request, status int, code, message string) {
	if expectsContinue(r) {
		w.Header().Set("Connection", "close")
	}
	writeJSON(w, status, map[string]any{
		"error": map[string]any{
			"code":    code,
			"message": message,
		},
	})
}
