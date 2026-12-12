package auth

import (
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/netip"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"golang.org/x/crypto/scrypt"
)

const (
	// APITokenHeader is the desktop loopback header shared with Tauri.
	APITokenHeader = "X-GFC-Token"
	// SessionCookiePrefix scopes remote session cookies per listening port (#2647).
	SessionCookiePrefix = "wgse_session"

	minPasswordLen  = 8
	maxPasswordLen  = 256
	defaultScryptLN = 15 // N = 32768 (matches gui/app/web/src/server/remote-access-config.ts)
	defaultScryptR  = 8
	defaultScryptP  = 1
	scryptKeyLen    = 32
	scryptSaltLen   = 16
	sessionLifetime = 30 * 24 * time.Hour
)

var (
	// Matches Node's remote-access-config.ts format:
	// scrypt$ln=15,r=8,p=1$<base64url-salt>$<base64url-digest>
	scryptHashPattern = regexp.MustCompile(`^scrypt\$ln=(\d{2}),r=(\d{1,2}),p=(\d)\$([A-Za-z0-9_-]{22,44})\$([A-Za-z0-9_-]{43,86})$`)

	sessionValuePattern = regexp.MustCompile(`^([a-f0-9]{32})\.([A-Za-z0-9_-]{43})$`)

	remoteJobReadPattern     = regexp.MustCompile(`^/api/next/jobs/[A-Za-z0-9-]+(?:/(?:events|outputs|relatedness|report|variants))?$`)
	remoteFileRoutePattern   = regexp.MustCompile(`^/api/next/files/(?:jobs/[A-Za-z0-9-]+/[A-Za-z0-9_-]{43}|library/[a-f0-9]{64})/(?:view|download)$`)
	remotePersonPhotoPattern = regexp.MustCompile(`^/api/next/people/(?:[a-f0-9]{32}|[a-f0-9]{64})/photo$`)
)

// ErrInvalidPassword indicates a password failed length or character checks.
var ErrInvalidPassword = errors.New("invalid password")

// SessionCookieName returns a port-scoped cookie name to avoid cross-port collisions on localhost (#2647).
func SessionCookieName(port int) string {
	if port <= 0 {
		return SessionCookiePrefix
	}
	return fmt.Sprintf("%s_%d", SessionCookiePrefix, port)
}

// ValidateRemotePassword enforces the same bounds as Node's remote-access-config.ts.
func ValidateRemotePassword(password string) error {
	if strings.ContainsRune(password, 0) {
		return fmt.Errorf("%w: contains NUL byte", ErrInvalidPassword)
	}
	if len(password) < minPasswordLen {
		return fmt.Errorf("%w: must be at least %d characters", ErrInvalidPassword, minPasswordLen)
	}
	if len(password) > maxPasswordLen {
		return fmt.Errorf("%w: must be at most %d characters", ErrInvalidPassword, maxPasswordLen)
	}
	return nil
}

// HashRemotePassword derives a Node-compatible scrypt hash string.
func HashRemotePassword(password string) (string, error) {
	if err := ValidateRemotePassword(password); err != nil {
		return "", err
	}
	salt := make([]byte, scryptSaltLen)
	if _, err := rand.Read(salt); err != nil {
		return "", fmt.Errorf("generate salt: %w", err)
	}
	derived, err := scrypt.Key([]byte(password), salt, 1<<defaultScryptLN, defaultScryptR, defaultScryptP, scryptKeyLen)
	if err != nil {
		return "", fmt.Errorf("derive scrypt key: %w", err)
	}
	return fmt.Sprintf(
		"scrypt$ln=%d,r=%d,p=%d$%s$%s",
		defaultScryptLN,
		defaultScryptR,
		defaultScryptP,
		base64.RawURLEncoding.EncodeToString(salt),
		base64.RawURLEncoding.EncodeToString(derived),
	), nil
}

type parsedScryptHash struct {
	n      int
	r      int
	p      int
	salt   []byte
	digest []byte
}

func parseScryptHash(stored string) (parsedScryptHash, bool) {
	m := scryptHashPattern.FindStringSubmatch(stored)
	if m == nil {
		return parsedScryptHash{}, false
	}
	ln, err := strconv.Atoi(m[1])
	if err != nil || ln < 14 || ln > 18 {
		return parsedScryptHash{}, false
	}
	r, err := strconv.Atoi(m[2])
	if err != nil || r < 8 || r > 16 {
		return parsedScryptHash{}, false
	}
	p, err := strconv.Atoi(m[3])
	if err != nil || p < 1 || p > 4 {
		return parsedScryptHash{}, false
	}
	salt, err := base64.RawURLEncoding.DecodeString(m[4])
	if err != nil || len(salt) < 16 || len(salt) > 32 {
		return parsedScryptHash{}, false
	}
	digest, err := base64.RawURLEncoding.DecodeString(m[5])
	if err != nil || len(digest) < 32 || len(digest) > 64 {
		return parsedScryptHash{}, false
	}
	return parsedScryptHash{
		n:      1 << ln,
		r:      r,
		p:      p,
		salt:   salt,
		digest: digest,
	}, true
}

// VerifyRemotePassword verifies a password against a Node-compatible scrypt hash in constant time.
func VerifyRemotePassword(password, storedHash string) bool {
	if len(password) == 0 || len(password) > maxPasswordLen || strings.ContainsRune(password, 0) {
		return false
	}
	parsed, ok := parseScryptHash(storedHash)
	if !ok {
		return false
	}
	derived, err := scrypt.Key([]byte(password), parsed.salt, parsed.n, parsed.r, parsed.p, len(parsed.digest))
	if err != nil {
		return false
	}
	return subtle.ConstantTimeCompare(derived, parsed.digest) == 1
}

// ValidAPIToken compares the request desktop token against the expected token in constant time.
func ValidAPIToken(provided, expected string) bool {
	if expected == "" || len(provided) != len(expected) {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(provided), []byte(expected)) == 1
}

// IsLoopbackRemoteAddr reports whether an http.Request.RemoteAddr is a loopback IP.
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

// IsLocalDesktopRequest verifies both loopback source IP and valid x-gfc-token header.
func IsLocalDesktopRequest(r *http.Request, expectedToken string) bool {
	if !IsLoopbackRemoteAddr(r.RemoteAddr) {
		return false
	}
	return ValidAPIToken(r.Header.Get(APITokenHeader), expectedToken)
}

// IsRemoteSessionAllowedRoute mirrors the read-only remote route allow-list in remote-access.ts.
func IsRemoteSessionAllowedRoute(method, pathname string) bool {
	switch method {
	case http.MethodGet:
		return pathname == "/api/remote-access/status" ||
			pathname == "/api/locales" ||
			pathname == "/api/next/library" ||
			pathname == "/api/next/jobs" ||
			remoteJobReadPattern.MatchString(pathname) ||
			remoteFileRoutePattern.MatchString(pathname) ||
			remotePersonPhotoPattern.MatchString(pathname)
	case http.MethodHead:
		return remoteFileRoutePattern.MatchString(pathname) ||
			remotePersonPhotoPattern.MatchString(pathname)
	case http.MethodPost:
		return pathname == "/api/remote-access/logout" ||
			pathname == "/api/next/settings" ||
			remoteFileRoutePattern.MatchString(pathname)
	default:
		return false
	}
}

// Session represents an authenticated remote-access browser session.
type Session struct {
	ID         string    `json:"id"`
	CreatedAt  time.Time `json:"createdAt"`
	LastSeenAt time.Time `json:"lastSeenAt"`
	ExpiresAt  time.Time `json:"expiresAt"`

	secretHash [32]byte
}

// SessionStore manages active remote-access sessions in memory.
type SessionStore struct {
	mu       sync.RWMutex
	sessions map[string]*Session
	now      func() time.Time
}

// NewSessionStore constructs a SessionStore using time.Now.
func NewSessionStore() *SessionStore {
	return &SessionStore{
		sessions: make(map[string]*Session),
		now:      time.Now,
	}
}

// Create generates a new session and returns its cookie value ("<id>.<secret>") and session metadata.
func (s *SessionStore) Create() (cookieValue string, sess Session, err error) {
	idBytes := make([]byte, 16)
	secretBytes := make([]byte, 32)
	if _, err := rand.Read(idBytes); err != nil {
		return "", Session{}, err
	}
	if _, err := rand.Read(secretBytes); err != nil {
		return "", Session{}, err
	}
	id := hex.EncodeToString(idBytes)
	secret := base64.RawURLEncoding.EncodeToString(secretBytes)
	now := s.now().UTC()
	stored := &Session{
		ID:         id,
		CreatedAt:  now,
		LastSeenAt: now,
		ExpiresAt:  now.Add(sessionLifetime),
		secretHash: sha256.Sum256([]byte(secret)),
	}
	s.mu.Lock()
	s.sessions[id] = stored
	s.mu.Unlock()
	return id + "." + secret, *stored, nil
}

// Validate checks a cookie value and returns the session if valid and unexpired.
func (s *SessionStore) Validate(cookieValue string) (Session, bool) {
	m := sessionValuePattern.FindStringSubmatch(cookieValue)
	if m == nil {
		return Session{}, false
	}
	id, secret := m[1], m[2]
	gotHash := sha256.Sum256([]byte(secret))

	s.mu.RLock()
	stored, ok := s.sessions[id]
	if !ok {
		s.mu.RUnlock()
		return Session{}, false
	}
	now := s.now().UTC()
	expired := now.After(stored.ExpiresAt)
	match := subtle.ConstantTimeCompare(gotHash[:], stored.secretHash[:]) == 1
	copySess := *stored
	s.mu.RUnlock()

	if expired {
		s.Revoke(id)
		return Session{}, false
	}
	if !match {
		return Session{}, false
	}
	return copySess, true
}

// AuthenticateRequest extracts the named session cookie (rejecting duplicates) and validates it.
func (s *SessionStore) AuthenticateRequest(r *http.Request, cookieName string) (Session, bool) {
	var found string
	count := 0
	for _, c := range r.Cookies() {
		if c.Name == cookieName {
			found = c.Value
			count++
		}
	}
	if count != 1 {
		return Session{}, false
	}
	return s.Validate(found)
}

// Revoke removes a session by ID.
func (s *SessionStore) Revoke(id string) {
	s.mu.Lock()
	delete(s.sessions, id)
	s.mu.Unlock()
}

// BuildSessionCookie builds an HttpOnly SameSite=Strict cookie for the given port.
func BuildSessionCookie(cookieName, value string, secure, clear bool) *http.Cookie {
	if clear {
		return &http.Cookie{
			Name:     cookieName,
			Value:    "",
			Path:     "/",
			MaxAge:   -1,
			HttpOnly: true,
			Secure:   secure,
			SameSite: http.SameSiteStrictMode,
		}
	}
	return &http.Cookie{
		Name:     cookieName,
		Value:    value,
		Path:     "/",
		MaxAge:   int(sessionLifetime.Seconds()),
		HttpOnly: true,
		Secure:   secure,
		SameSite: http.SameSiteStrictMode,
	}
}
