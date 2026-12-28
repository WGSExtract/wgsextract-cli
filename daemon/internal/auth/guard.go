package auth

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/base64"
	"fmt"
	"net"
	"net/http"
	"net/netip"
	"regexp"
	"strconv"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

var (
	defaultPolicySnapshot = policy.Default()
	defaultRemotePolicy   = defaultPolicySnapshot.PrivacyRedaction.RemoteSession

	// APITokenHeader is the desktop loopback header shared with Tauri.
	APITokenHeader = defaultPolicySnapshot.Limits.Auth.APITokenHeader
	// RemoteSessionCookie is the port-agnostic remote session cookie name (#2647).
	RemoteSessionCookie = defaultPolicySnapshot.Limits.Auth.RemoteSessionCookie

	minimumAPITokenLength = defaultPolicySnapshot.Limits.Auth.MinAPITokenLength

	// ContentSecurityPolicy matches policy/defaults/limits.json.
	ContentSecurityPolicy = defaultPolicySnapshot.Limits.CSP.App
)

func makeStringSet(items []string) map[string]struct{} {
	out := make(map[string]struct{}, len(items))
	for _, item := range items {
		out[item] = struct{}{}
	}
	return out
}

func compileRegexList(patterns []string) []*regexp.Regexp {
	out := make([]*regexp.Regexp, 0, len(patterns))
	for _, pattern := range patterns {
		out = append(out, regexp.MustCompile(pattern))
	}
	return out
}

func matchesAnyRegex(patterns []*regexp.Regexp, value string) bool {
	for _, re := range patterns {
		if re.MatchString(value) {
			return true
		}
	}
	return false
}

var (
	loopbackHostnames = []string{"127.0.0.1", "localhost", "[::1]"}

	apiTokenFormatPattern    = regexp.MustCompile(`^[A-Za-z0-9_-]+$`)
	personPhotoUploadPattern = regexp.MustCompile(`^/(?:v1/library|api/next)/people/(?:[a-f0-9]{32}|[a-f0-9]{64})/photo$`)
	forwardedProtoHTTPSRe    = regexp.MustCompile(`(?i)(?:^|[;,\s])proto="?https"?(?:$|[;,\s])`)
	explicitPortV6Re         = regexp.MustCompile(`\]:\d+$`)
	explicitPortV4Re         = regexp.MustCompile(`:\d+$`)

	remoteAllowedGetExact     = makeStringSet(defaultRemotePolicy.AllowedGetExact)
	remoteAllowedGetPatterns  = compileRegexList(defaultRemotePolicy.AllowedGetPatterns)
	remoteAllowedHeadPatterns = compileRegexList(defaultRemotePolicy.AllowedHeadPatterns)
	remoteAllowedPostExact    = makeStringSet(defaultRemotePolicy.AllowedPostExact)
	remoteAllowedPostPatterns = compileRegexList(defaultRemotePolicy.AllowedPostPatterns)

	allowedPhotoMediaTypes = makeStringSet(defaultPolicySnapshot.Limits.PersonPhoto.AllowedMediaTypes)
)

type contextKey int

const (
	remoteListenerKey contextKey = iota + 1
	localPortOverrideKey
)

// WithRemoteListener returns a shallow copy of r tagged as arriving on the dedicated remote-access listener.
func WithRemoteListener(r *http.Request) *http.Request {
	return r.WithContext(context.WithValue(r.Context(), remoteListenerKey, true))
}

// IsRemoteListenerRequest reports whether r arrived on the dedicated remote-access listener.
func IsRemoteListenerRequest(r *http.Request) bool {
	v, _ := r.Context().Value(remoteListenerKey).(bool)
	return v
}

// WithLocalPort attaches an explicit local port to r's context (useful in unit tests using httptest.NewRequest).
func WithLocalPort(r *http.Request, port int) *http.Request {
	return r.WithContext(context.WithValue(r.Context(), localPortOverrideKey, port))
}

// LocalPortFromRequest determines the listener port that received r, falling back to fallbackPort.
func LocalPortFromRequest(r *http.Request, fallbackPort int) int {
	if p, ok := r.Context().Value(localPortOverrideKey).(int); ok && p > 0 {
		return p
	}
	if addr, ok := r.Context().Value(http.LocalAddrContextKey).(net.Addr); ok && addr != nil {
		if tcp, ok := addr.(*net.TCPAddr); ok && tcp.Port > 0 {
			return tcp.Port
		}
		if _, portStr, err := net.SplitHostPort(addr.String()); err == nil {
			if p, err := strconv.Atoi(portStr); err == nil && p > 0 {
				return p
			}
		}
	}
	return fallbackPort
}

// HasForwardedHeaders reports whether r carries Forwarded or any X-Forwarded-* header.
func HasForwardedHeaders(r *http.Request) bool {
	if r == nil || r.Header == nil {
		return false
	}
	for name, vals := range r.Header {
		if len(vals) == 0 {
			continue
		}
		lower := strings.ToLower(name)
		if lower == "forwarded" || strings.HasPrefix(lower, "x-forwarded-") {
			return true
		}
	}
	return false
}

// GenerateAPIToken produces a 32-byte URL-safe random desktop API token.
func GenerateAPIToken() (string, error) {
	b := make([]byte, 32)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(b), nil
}

// ValidateAPITokenFormat validates a launcher-supplied GFC_API_TOKEN.
func ValidateAPITokenFormat(token string) error {
	if len(token) < minimumAPITokenLength || !apiTokenFormatPattern.MatchString(token) {
		return fmt.Errorf("GFC_API_TOKEN must be at least %d URL-safe characters", minimumAPITokenLength)
	}
	return nil
}

// ValidAPIToken compares the request desktop token against the expected token in constant time.
func ValidAPIToken(provided, expected string) bool {
	if expected == "" || len(provided) != len(expected) {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(provided), []byte(expected)) == 1
}

// ApplySecurityHeaders sets the baseline CSP and browser isolation headers.
func ApplySecurityHeaders(w http.ResponseWriter) {
	h := w.Header()
	h.Set("Content-Security-Policy", ContentSecurityPolicy)
	h.Set("X-Content-Type-Options", "nosniff")
	h.Set("Referrer-Policy", "no-referrer")
	h.Set("Cross-Origin-Resource-Policy", "same-origin")
	h.Set("Cross-Origin-Opener-Policy", "same-origin")
}

// IsLoopbackRemoteAddr reports whether an http.Request.RemoteAddr or IP string is a numeric loopback IP.
func IsLoopbackRemoteAddr(remoteAddr string) bool {
	host := remoteAddr
	if h, _, err := net.SplitHostPort(remoteAddr); err == nil {
		host = h
	}
	host = strings.TrimPrefix(strings.TrimSuffix(host, "]"), "[")
	if i := strings.IndexByte(host, '%'); i >= 0 {
		host = host[:i]
	}
	addr, err := netip.ParseAddr(host)
	if err != nil {
		return false
	}
	return addr.Unmap().IsLoopback()
}

func isLocalAddrLoopback(r *http.Request) bool {
	addr, ok := r.Context().Value(http.LocalAddrContextKey).(net.Addr)
	if !ok || addr == nil {
		// Unit tests using httptest.NewRequest do not populate http.LocalAddrContextKey.
		return true
	}
	return IsLoopbackRemoteAddr(addr.String())
}

// IsHTTPSRequest reports whether r arrived over TLS or via a trusted loopback TLS-terminating proxy.
func IsHTTPSRequest(r *http.Request) bool {
	if r == nil {
		return false
	}
	if r.TLS != nil {
		return true
	}
	if IsLoopbackRemoteAddr(r.RemoteAddr) {
		if xfp := r.Header.Get("X-Forwarded-Proto"); xfp != "" {
			first, _, _ := strings.Cut(xfp, ",")
			if strings.EqualFold(strings.TrimSpace(first), "https") {
				return true
			}
		}
		if fwd := r.Header.Get("Forwarded"); fwd != "" && forwardedProtoHTTPSRe.MatchString(fwd) {
			return true
		}
	}
	return false
}

func hasExplicitPort(hostname string) bool {
	if strings.HasPrefix(hostname, "[") {
		return explicitPortV6Re.MatchString(hostname)
	}
	return explicitPortV4Re.MatchString(hostname)
}

// AllowedHosts computes the exact Host header allow-list for r.
func AllowedHosts(r *http.Request, listenPort int, extraHostnames []string) map[string]struct{} {
	port := LocalPortFromRequest(r, listenPort)
	https := IsHTTPSRequest(r)
	allowed := make(map[string]struct{}, len(loopbackHostnames)+len(extraHostnames)*2)
	for _, h := range loopbackHostnames {
		lower := strings.ToLower(h)
		if port > 0 {
			allowed[fmt.Sprintf("%s:%d", lower, port)] = struct{}{}
		}
		if !https && port == 80 {
			allowed[lower] = struct{}{}
		}
	}
	for _, raw := range extraHostnames {
		hostname := strings.ToLower(strings.TrimSpace(raw))
		if hostname == "" {
			continue
		}
		if hasExplicitPort(hostname) {
			allowed[hostname] = struct{}{}
		} else {
			if port > 0 {
				allowed[fmt.Sprintf("%s:%d", hostname, port)] = struct{}{}
			}
			if https || port == 80 {
				allowed[hostname] = struct{}{}
			}
		}
	}
	return allowed
}

// HasLoopbackRequestHost reports whether r.Host is an allowed loopback host for this listener port.
func HasLoopbackRequestHost(r *http.Request, listenPort int) bool {
	allowed := AllowedHosts(r, listenPort, nil)
	_, ok := allowed[strings.ToLower(r.Host)]
	return ok
}

// IsLocalDesktopRequest checks desktop loopback isolation (#2647):
// Direct loopback desktop traffic without forwarded headers and NOT on the remote listener.
// Crucially, browser cookies are port-agnostic across 127.0.0.1/localhost (RFC 6265 §8.5),
// so carrying a wgse_session cookie on direct loopback desktop traffic NEVER strips desktop trust.
func IsLocalDesktopRequest(r *http.Request, listenPort int) bool {
	if IsRemoteListenerRequest(r) || HasForwardedHeaders(r) {
		return false
	}
	return HasLoopbackRequestHost(r, listenPort) &&
		IsLoopbackRemoteAddr(r.RemoteAddr) &&
		isLocalAddrLoopback(r)
}

// IsTrustedDesktopRequest is true only for direct loopback desktop requests
// (never remote-listener, forwarded, or non-loopback traffic; unaffected by port-shared wgse_session cookies).
func IsTrustedDesktopRequest(r *http.Request, listenPort int) bool {
	return !IsRemoteListenerRequest(r) && !HasForwardedHeaders(r) && IsLocalDesktopRequest(r, listenPort)
}

// CookieHeaderValue joins all Cookie header fields on r so multi-header requests
// (HTTP/2 and multi-field HTTP/1.1) are parsed consistently.
func CookieHeaderValue(r *http.Request) string {
	if r == nil || r.Header == nil {
		return ""
	}
	vals := r.Header.Values("Cookie")
	if len(vals) == 0 {
		return ""
	}
	if len(vals) == 1 {
		return vals[0]
	}
	return strings.Join(vals, "; ")
}

// ExtractNamedCookies returns all cookie values matching name from a raw Cookie header.
func ExtractNamedCookies(cookieHeader, name string) []string {
	if cookieHeader == "" {
		return nil
	}
	prefix := name + "="
	var values []string
	for _, part := range strings.Split(cookieHeader, ";") {
		trimmed := strings.TrimSpace(part)
		if strings.HasPrefix(trimmed, prefix) {
			values = append(values, trimmed[len(prefix):])
		}
	}
	return values
}

// Keep HTTP's existing name. Browsers won't let HTTP replace a Secure
// cookie with the same name, even when the listener switches back to HTTP.
func sessionCookieName(https bool) string {
	if https {
		return "__Host-" + RemoteSessionCookie
	}
	return RemoteSessionCookie
}

// HasSessionCookie checks for the session cookie name used by this transport.
func HasSessionCookie(cookieHeader string, https bool) bool {
	return len(ExtractNamedCookies(cookieHeader, sessionCookieName(https))) > 0
}

// HasRemoteSessionCookie is true when a request carries a session cookie on non-desktop traffic
// (remote listener, forwarded proxy traffic, or non-loopback host/socket) (#2647).
func HasRemoteSessionCookie(r *http.Request, listenPort int) bool {
	return !IsLocalDesktopRequest(r, listenPort) && HasSessionCookie(CookieHeaderValue(r), IsHTTPSRequest(r))
}

// IsJobServerBridgePath reports whether pathname targets the /v1 upstream job-server bridge.
func IsJobServerBridgePath(pathname string) bool {
	return pathname == "/v1" || strings.HasPrefix(pathname, "/v1/")
}

// IsRemoteSessionAllowedRoute enforces the strict read-only remote allow-list from policy/defaults/privacy_redaction.json.
func IsRemoteSessionAllowedRoute(method, pathname string) bool {
	switch method {
	case http.MethodGet:
		if _, ok := remoteAllowedGetExact[pathname]; ok {
			return true
		}
		return matchesAnyRegex(remoteAllowedGetPatterns, pathname)
	case http.MethodHead:
		return matchesAnyRegex(remoteAllowedHeadPatterns, pathname)
	case http.MethodPost:
		if _, ok := remoteAllowedPostExact[pathname]; ok {
			return true
		}
		return matchesAnyRegex(remoteAllowedPostPatterns, pathname)
	default:
		return false
	}
}

// RemoteAccessSuppressedError returns the fail-closed 403 error used when rollback suppression is active.
func RemoteAccessSuppressedError() *HTTPError {
	return &HTTPError{
		Status:  http.StatusForbidden,
		Message: defaultPolicySnapshot.ResolvedTexts[defaultRemotePolicy.SuppressedTextKey],
		Code:    defaultRemotePolicy.SuppressedCode,
	}
}

// GuardOptions configures GuardRequest for a single HTTP request.
type GuardOptions struct {
	APIToken               string
	ListenPort             int
	Hostnames              []string
	AllowNavigation        func() bool
	AllowPublicAuth        bool
	RemoteSession          *SessionSummary
	RemoteAccessSuppressed bool
}

// GuardRequest enforces Host allow-list, Origin CSRF check, desktop token / remote session boundary,
// remote route allow-list, and POST Content-Type validation.
func GuardRequest(r *http.Request, pathname string, opts GuardOptions) *HTTPError {
	hostLower := strings.ToLower(r.Host)
	allowed := AllowedHosts(r, opts.ListenPort, opts.Hostnames)
	if _, ok := allowed[hostLower]; !ok {
		return &HTTPError{Status: http.StatusForbidden, Message: "Request host is not allowed.", Code: "bad_host"}
	}

	if origin := r.Header.Get("Origin"); origin != "" {
		scheme := "http"
		if IsHTTPSRequest(r) {
			scheme = "https"
		}
		expectedOrigin := scheme + "://" + hostLower
		if strings.ToLower(origin) != expectedOrigin {
			return &HTTPError{Status: http.StatusForbidden, Message: "Cross-origin requests are not allowed.", Code: "bad_origin"}
		}
	}

	if !strings.HasPrefix(pathname, "/api/") && !IsJobServerBridgePath(pathname) {
		return nil
	}

	_, hasTokenHeader := r.Header[http.CanonicalHeaderKey(APITokenHeader)]
	if hasTokenHeader {
		supplied := r.Header.Get(APITokenHeader)
		if !IsLocalDesktopRequest(r, opts.ListenPort) || !ValidAPIToken(supplied, opts.APIToken) {
			return &HTTPError{Status: http.StatusUnauthorized, Message: "Missing or invalid API token.", Code: "unauthorized"}
		}
	} else if opts.AllowPublicAuth {
		// Public remote-access auth endpoints still require Host, Origin, and JSON Content-Type checks.
	} else if opts.RemoteAccessSuppressed && HasRemoteSessionCookie(r, opts.ListenPort) {
		return RemoteAccessSuppressedError()
	} else if opts.RemoteSession != nil {
		if !IsRemoteSessionAllowedRoute(r.Method, pathname) {
			return &HTTPError{Status: http.StatusForbidden, Message: "This action is not allowed from a remote session.", Code: "remote_forbidden"}
		}
	} else if opts.AllowNavigation == nil || !opts.AllowNavigation() {
		return &HTTPError{Status: http.StatusUnauthorized, Message: "Missing or invalid API token.", Code: "unauthorized"}
	}

	if r.Method == http.MethodPost || (r.Method == http.MethodPut && personPhotoUploadPattern.MatchString(pathname)) {
		mt := mediaType(r.Header.Get("Content-Type"))
		if personPhotoUploadPattern.MatchString(pathname) {
			if _, ok := allowedPhotoMediaTypes[mt]; mt == "" || (mt != "application/octet-stream" && !ok) {
				return &HTTPError{
					Status:  http.StatusUnsupportedMediaType,
					Message: "Photo uploads must use a supported image Content-Type.",
					Code:    "unsupported_media_type",
				}
			}
		} else if mt != "application/json" {
			return &HTTPError{
				Status:  http.StatusUnsupportedMediaType,
				Message: "API requests must use Content-Type: application/json.",
				Code:    "unsupported_media_type",
			}
		}
	}

	return nil
}

func mediaType(headerVal string) string {
	first, _, _ := strings.Cut(headerVal, ";")
	return strings.ToLower(strings.TrimSpace(first))
}

// BuildSessionCookie builds an HttpOnly SameSite=Strict session cookie.
func BuildSessionCookie(value string, https, clear bool) *http.Cookie {
	if clear {
		return &http.Cookie{
			Name:     sessionCookieName(https),
			Value:    "",
			Path:     "/",
			MaxAge:   -1,
			HttpOnly: true,
			Secure:   https,
			SameSite: http.SameSiteStrictMode,
		}
	}
	return &http.Cookie{
		Name:     sessionCookieName(https),
		Value:    value,
		Path:     "/",
		MaxAge:   int(sessionLifetime.Seconds()),
		HttpOnly: true,
		Secure:   https,
		SameSite: http.SameSiteStrictMode,
	}
}

// SummarizeDevice extracts a concise OS + browser label from a User-Agent header.
func SummarizeDevice(userAgent string) string {
	if len(userAgent) > 512 {
		userAgent = userAgent[:512]
	}
	lower := strings.ToLower(userAgent)
	var osLabel string
	switch {
	case strings.Contains(lower, "iphone"):
		osLabel = "iPhone"
	case strings.Contains(lower, "ipad"):
		osLabel = "iPad"
	case strings.Contains(lower, "android"):
		osLabel = "Android"
	case strings.Contains(lower, "macintosh") || strings.Contains(lower, "mac os x"):
		osLabel = "macOS"
	case strings.Contains(lower, "windows"):
		osLabel = "Windows"
	case strings.Contains(lower, "cros"):
		osLabel = "ChromeOS"
	case strings.Contains(lower, "linux"):
		osLabel = "Linux"
	}

	var browser string
	switch {
	case strings.Contains(lower, "edg/") || strings.Contains(lower, "edga/") || strings.Contains(lower, "edgios/"):
		browser = "Edge"
	case strings.Contains(lower, "fxios/") || strings.Contains(lower, "firefox/"):
		browser = "Firefox"
	case strings.Contains(lower, "crios/") || strings.Contains(lower, "chrome/"):
		browser = "Chrome"
	case strings.Contains(lower, "safari/") && !strings.Contains(lower, "chrome") && !strings.Contains(lower, "chromium"):
		browser = "Safari"
	}

	if osLabel != "" && browser != "" {
		return osLabel + " · " + browser
	}
	if osLabel != "" {
		return osLabel
	}
	if browser != "" {
		return browser
	}
	return "Other device"
}
