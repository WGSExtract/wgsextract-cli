package auth

import (
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

var (
	defaultSessionLimits     = policy.Default().Limits.Auth
	sessionLifetime          = time.Duration(defaultSessionLimits.SessionLifetimeSeconds) * time.Second
	defaultRateLimitWindow   = time.Duration(defaultSessionLimits.RateLimitWindowSeconds) * time.Second
	defaultMaxAttemptsPerIP  = defaultSessionLimits.MaxAttemptsPerIP
	defaultMaxGlobalAttempts = defaultSessionLimits.MaxGlobalAttempts
	maxActiveSessions        = defaultSessionLimits.MaxActiveSessions
	lastSeenPersistInterval  = time.Duration(defaultSessionLimits.LastSeenPersistIntervalSeconds) * time.Second
)

var (
	sessionValuePattern = regexp.MustCompile(`^([a-f0-9]{32})\.([A-Za-z0-9_-]{43})$`)
	sessionIDPattern    = regexp.MustCompile(`^[a-f0-9]{32}$`)
	hex64Pattern        = regexp.MustCompile(`^[a-f0-9]{64}$`)
	dummySecretHash     = make([]byte, 32)
)

// ErrSessionStoreUnreadable is returned when the sessions file exists but cannot be read or parsed,
// enforcing fail-closed behavior (#2377, #2398).
var ErrSessionStoreUnreadable = &HTTPError{
	Status:  http.StatusInternalServerError,
	Message: "Couldn't read the remote access sessions file, so it wasn't changed.",
	Code:    "remote_session_store_unreadable",
}

// IsValidSessionID reports whether id is a valid 32-character lowercase hex session identifier.
func IsValidSessionID(id string) bool {
	return sessionIDPattern.MatchString(id)
}

// SessionSummary is the public metadata for a remote-access session.
type SessionSummary struct {
	ID         string `json:"id"`
	Device     string `json:"device"`
	CreatedAt  string `json:"createdAt"`
	LastSeenAt string `json:"lastSeenAt"`
	ExpiresAt  string `json:"expiresAt"`
}

type storedSession struct {
	ID                  string `json:"id"`
	Device              string `json:"device"`
	CreatedAt           string `json:"createdAt"`
	LastSeenAt          string `json:"lastSeenAt"`
	ExpiresAt           string `json:"expiresAt"`
	SecretHash          string `json:"secretHash"`
	PasswordFingerprint string `json:"passwordFingerprint"`
	// Legacy sessions have no transport field and remain valid only over HTTP.
	HTTPS bool `json:"https,omitempty"`

	lastPersistedSeen time.Time
}

func (s *storedSession) summary() SessionSummary {
	return SessionSummary{
		ID:         s.ID,
		Device:     s.Device,
		CreatedAt:  s.CreatedAt,
		LastSeenAt: s.LastSeenAt,
		ExpiresAt:  s.ExpiresAt,
	}
}

func (s *storedSession) valid() bool {
	return sessionIDPattern.MatchString(s.ID) &&
		s.CreatedAt != "" &&
		s.LastSeenAt != "" &&
		s.ExpiresAt != "" &&
		hex64Pattern.MatchString(s.SecretHash) &&
		hex64Pattern.MatchString(s.PasswordFingerprint)
}

// LoginOutcome classifies the final result of a reserved login attempt.
type LoginOutcome int

const (
	LoginAborted LoginOutcome = iota
	LoginFailed
	LoginSucceeded
)

// SessionStoreOptions configures a persistent SessionStore.
type SessionStoreOptions struct {
	StorePath         func() string
	Now               func() time.Time
	SessionLifetime   time.Duration
	MaxAttempts       int
	MaxGlobalAttempts int
	Window            time.Duration
}

type trackedStream struct {
	cancel func()
	timer  *time.Timer
}

// SessionStore manages persistent remote-access sessions, rate limiting, fail-closed
// unreadable-store protection, multi-instance coordination via shared settings file lock,
// and active SSE/stream revocation and expiry cancellation.
type SessionStore struct {
	ioMu sync.Mutex // serializes disk read-modify-write operations; always acquired before mu
	mu   sync.Mutex // guards all in-memory maps and flags

	storePath         func() string
	now               func() time.Time
	lifetime          time.Duration
	maxAttempts       int
	maxGlobalAttempts int
	window            time.Duration

	suppressed             bool
	loadedPath             string
	loadedStoreReadErr     error
	sessions               map[string]*storedSession
	lastPersistedSeen      map[string]time.Time
	pendingRevocations     map[string]map[string]struct{}
	sessionStoreFiles      map[string]map[string]struct{}
	signOutAllIntents      map[string]struct{}
	signOutAllMarkerFailed map[string]struct{}

	nextStreamID  uint64
	activeStreams map[string]map[uint64]trackedStream
	closed        bool
	timerWG       sync.WaitGroup

	nextAttemptID         uint64
	failedByClient        map[string][]time.Time
	failedGlobal          []time.Time
	inFlightClient        map[string]map[uint64]struct{}
	inFlightGlobal        map[uint64]struct{}
	onBeforeRevokeAllLock func()
}

// NewSessionStore constructs a SessionStore with optional persistence and rate limiting.
func NewSessionStore(opts ...SessionStoreOptions) *SessionStore {
	var o SessionStoreOptions
	if len(opts) > 0 {
		o = opts[0]
	}
	if o.Now == nil {
		o.Now = time.Now
	}
	if o.SessionLifetime <= 0 {
		o.SessionLifetime = sessionLifetime
	}
	if o.MaxAttempts <= 0 {
		o.MaxAttempts = defaultMaxAttemptsPerIP
	}
	if o.MaxGlobalAttempts <= 0 {
		o.MaxGlobalAttempts = defaultMaxGlobalAttempts
	}
	if o.Window <= 0 {
		o.Window = defaultRateLimitWindow
	}
	return &SessionStore{
		storePath:              o.StorePath,
		now:                    o.Now,
		lifetime:               o.SessionLifetime,
		maxAttempts:            o.MaxAttempts,
		maxGlobalAttempts:      o.MaxGlobalAttempts,
		window:                 o.Window,
		sessions:               make(map[string]*storedSession),
		lastPersistedSeen:      make(map[string]time.Time),
		pendingRevocations:     make(map[string]map[string]struct{}),
		sessionStoreFiles:      make(map[string]map[string]struct{}),
		signOutAllIntents:      make(map[string]struct{}),
		signOutAllMarkerFailed: make(map[string]struct{}),
		activeStreams:          make(map[string]map[uint64]trackedStream),
		failedByClient:         make(map[string][]time.Time),
		inFlightClient:         make(map[string]map[uint64]struct{}),
		inFlightGlobal:         make(map[uint64]struct{}),
	}
}

// SetSuppressed updates the rollback-suppression flag atomically with active-stream cancellation.
// When suppressed becomes true, all active streams are immediately canceled and any concurrent
// TrackStream call either was already registered (and canceled) or observes suppressed=true.
func (s *SessionStore) SetSuppressed(suppressed bool) {
	s.mu.Lock()
	s.suppressed = suppressed
	var cancels []func()
	if suppressed {
		cancels = s.collectAllStreamsLocked()
	}
	s.mu.Unlock()
	invokeCancels(cancels)
}

// IsSuppressed reports whether remote-access rollback suppression is currently active.
func (s *SessionStore) IsSuppressed() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.suppressed
}

func signOutAllMarkerPath(target string) string {
	return target + ".sign-out-all"
}

func canonicalStoreTarget(raw string) string {
	if raw == "" {
		return ""
	}
	if resolved, err := RealPathAllowingMissing(raw); err == nil {
		return resolved
	}
	return raw
}

func hasSignOutAllMarker(target string) (bool, error) {
	marker := signOutAllMarkerPath(target)
	info, err := os.Lstat(marker)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return false, nil
		}
		return false, &HTTPError{
			Status:  ErrSessionStoreUnreadable.Status,
			Message: ErrSessionStoreUnreadable.Message,
			Code:    ErrSessionStoreUnreadable.Code,
			Cause:   err,
		}
	}
	if info.Mode().IsRegular() {
		return true, nil
	}
	return false, &HTTPError{
		Status:  ErrSessionStoreUnreadable.Status,
		Message: ErrSessionStoreUnreadable.Message,
		Code:    ErrSessionStoreUnreadable.Code,
		Cause:   errors.New("sign-out-all marker is not a regular file"),
	}
}

func readStoredSessions(target string) (map[string]*storedSession, bool, error) {
	data, err := os.ReadFile(target)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, false, nil
		}
		return nil, false, &HTTPError{
			Status:  ErrSessionStoreUnreadable.Status,
			Message: ErrSessionStoreUnreadable.Message,
			Code:    ErrSessionStoreUnreadable.Code,
			Cause:   err,
		}
	}
	var rawItems []json.RawMessage
	if err := json.Unmarshal(data, &rawItems); err != nil || rawItems == nil {
		return nil, false, &HTTPError{
			Status:  ErrSessionStoreUnreadable.Status,
			Message: ErrSessionStoreUnreadable.Message,
			Code:    ErrSessionStoreUnreadable.Code,
			Cause:   err,
		}
	}
	out := make(map[string]*storedSession, len(rawItems))
	for _, raw := range rawItems {
		var item storedSession
		if err := json.Unmarshal(raw, &item); err == nil && item.valid() {
			cp := item
			out[cp.ID] = &cp
		}
	}
	return out, true, nil
}

func (s *SessionStore) currentStorePath() string {
	if s.storePath == nil {
		return ""
	}
	return canonicalStoreTarget(s.storePath())
}

// reloadFromDiskLocked refreshes in-memory session state directly from target so revocations
// performed by other daemon instances sharing the same store take effect immediately.
// Returns any active-stream cancel callbacks for sessions that disappeared on disk.
func (s *SessionStore) reloadFromDiskLocked(target string) []func() {
	if target == "" {
		return nil
	}

	hasMarker, markerErr := hasSignOutAllMarker(target)
	if markerErr != nil {
		s.sessions = make(map[string]*storedSession)
		s.loadedPath = target
		s.loadedStoreReadErr = markerErr
		return s.collectAllStreamsLocked()
	}
	if hasMarker {
		s.signOutAllIntents[target] = struct{}{}
	}

	loaded, _, readErr := readStoredSessions(target)
	if readErr != nil {
		s.sessions = make(map[string]*storedSession)
		s.loadedPath = target
		s.loadedStoreReadErr = readErr
		return s.collectAllStreamsLocked()
	}
	if _, intent := s.signOutAllIntents[target]; intent {
		s.sessions = make(map[string]*storedSession)
		s.loadedPath = target
		s.loadedStoreReadErr = ErrSessionStoreUnreadable
		return s.collectAllStreamsLocked()
	}
	if loaded == nil {
		loaded = make(map[string]*storedSession)
	}
	for id := range s.pendingRevocations[target] {
		delete(loaded, id)
	}
	for id, sess := range loaded {
		if ts, ok := s.lastPersistedSeen[id]; ok {
			sess.lastPersistedSeen = ts
		}
	}

	s.sessions = loaded
	s.loadedPath = target
	s.loadedStoreReadErr = nil

	for id := range s.sessionStoreFiles {
		if _, exists := loaded[id]; !exists {
			s.forgetSessionStoreFileLocked(id, target)
		}
	}
	for id := range loaded {
		s.addSessionStoreFileLocked(id, target)
	}

	// Cancel any active streams whose session was revoked externally by another instance.
	var cancels []func()
	for id := range s.activeStreams {
		if _, exists := loaded[id]; !exists {
			cancels = append(cancels, s.collectSessionStreamsLocked(id)...)
		}
	}
	return cancels
}

func (s *SessionStore) addSessionStoreFileLocked(id, target string) {
	files, ok := s.sessionStoreFiles[id]
	if !ok {
		files = make(map[string]struct{})
		s.sessionStoreFiles[id] = files
	}
	files[target] = struct{}{}
}

func (s *SessionStore) forgetSessionStoreFileLocked(id, target string) {
	files, ok := s.sessionStoreFiles[id]
	if !ok {
		return
	}
	delete(files, target)
	if len(files) == 0 {
		delete(s.sessionStoreFiles, id)
		delete(s.lastPersistedSeen, id)
	}
}

func (s *SessionStore) addPendingRevocationLocked(target, id string) {
	s.forgetSessionStoreFileLocked(id, target)
	pending, ok := s.pendingRevocations[target]
	if !ok {
		pending = make(map[string]struct{})
		s.pendingRevocations[target] = pending
	}
	pending[id] = struct{}{}
}

func (s *SessionStore) clearPendingRevocationsLocked(target string, ids []string) {
	pending, ok := s.pendingRevocations[target]
	if !ok {
		return
	}
	for _, id := range ids {
		delete(pending, id)
	}
	if len(pending) == 0 {
		delete(s.pendingRevocations, target)
	}
}

func serializeSessions(sessions map[string]*storedSession) ([]byte, error) {
	list := make([]storedSession, 0, len(sessions))
	for _, item := range sessions {
		list = append(list, storedSession{
			ID:                  item.ID,
			Device:              item.Device,
			CreatedAt:           item.CreatedAt,
			LastSeenAt:          item.LastSeenAt,
			ExpiresAt:           item.ExpiresAt,
			SecretHash:          item.SecretHash,
			PasswordFingerprint: item.PasswordFingerprint,
			HTTPS:               item.HTTPS,
		})
	}
	sort.Slice(list, func(i, j int) bool { return list[i].ID < list[j].ID })
	return json.Marshal(list)
}

func (s *SessionStore) pendingRevocationIDsLocked(target string) []string {
	var ids []string
	for id := range s.pendingRevocations[target] {
		ids = append(ids, id)
	}
	return ids
}

// flushTargetWithLock performs a file-locked read-modify-write for one store target
// to apply either a pending Sign-out-all replacement or pending individual revocations.
func (s *SessionStore) flushTargetWithLock(target string) ([]func(), error) {
	s.mu.Lock()
	_, hasIntent := s.signOutAllIntents[target]
	s.mu.Unlock()

	var cancels []func()
	err := WithSettingsFileLock(target, func(canonical string) error {
		s.mu.Lock()
		defer s.mu.Unlock()

		_, intent := s.signOutAllIntents[target]
		if !intent && canonical != target {
			_, intent = s.signOutAllIntents[canonical]
		}
		if intent {
			rerr := s.replaceUnreadableStoreFileLocked(target, canonical)
			if s.loadedPath == target || s.loadedPath == canonical {
				cancels = append(cancels, s.collectAllStreamsLocked()...)
			}
			return rerr
		}

		stored, exists, rerr := readStoredSessions(canonical)
		if rerr != nil {
			if s.loadedPath == target || s.loadedPath == canonical {
				s.loadedStoreReadErr = rerr
			}
			return rerr
		}
		revoked := s.pendingRevocationIDsLocked(target)
		if canonical != target {
			revoked = append(revoked, s.pendingRevocationIDsLocked(canonical)...)
		}
		if exists {
			before := len(stored)
			for _, id := range revoked {
				delete(stored, id)
			}
			if len(stored) < before {
				data, merr := serializeSessions(stored)
				if merr != nil {
					return merr
				}
				if werr := writeFileAtomically(canonical, data, credentialFileMode); werr != nil {
					return werr
				}
			}
		}
		s.clearPendingRevocationsLocked(target, revoked)
		if canonical != target {
			s.clearPendingRevocationsLocked(canonical, revoked)
		}
		if s.loadedPath == target || s.loadedPath == canonical {
			if stored == nil {
				stored = make(map[string]*storedSession)
			}
			s.sessions = stored
			s.loadedStoreReadErr = nil
			for id := range s.activeStreams {
				if _, ok := stored[id]; !ok {
					cancels = append(cancels, s.collectSessionStreamsLocked(id)...)
				}
			}
		}
		return nil
	})
	if err != nil && hasIntent {
		s.mu.Lock()
		s.signOutAllMarkerFailed[target] = struct{}{}
		s.mu.Unlock()
	}
	return cancels, err
}

func (s *SessionStore) replaceUnreadableStoreFileLocked(keyTarget, canonical string) error {
	marker := signOutAllMarkerPath(canonical)
	// writeFileAtomically syncs both the marker file AND its parent directory.
	// Only clear signOutAllMarkerFailed when the durable marker write (including dir fsync) succeeds.
	if err := writeFileAtomically(marker, nil, credentialFileMode); err != nil {
		s.signOutAllMarkerFailed[keyTarget] = struct{}{}
	} else {
		delete(s.signOutAllMarkerFailed, keyTarget)
		delete(s.signOutAllMarkerFailed, canonical)
	}
	if err := writeFileAtomically(canonical, []byte("[]"), credentialFileMode); err != nil {
		return err
	}
	if err := os.Remove(marker); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if err := syncDirectoryFn(filepath.Dir(marker)); err != nil {
		return err
	}
	delete(s.signOutAllIntents, keyTarget)
	delete(s.signOutAllIntents, canonical)
	delete(s.signOutAllMarkerFailed, keyTarget)
	delete(s.signOutAllMarkerFailed, canonical)
	delete(s.pendingRevocations, keyTarget)
	delete(s.pendingRevocations, canonical)
	for id := range s.sessionStoreFiles {
		s.forgetSessionStoreFileLocked(id, keyTarget)
		s.forgetSessionStoreFileLocked(id, canonical)
	}
	s.sessions = make(map[string]*storedSession)
	if s.loadedPath == keyTarget || s.loadedPath == canonical {
		s.loadedStoreReadErr = nil
	}
	return nil
}

func (s *SessionStore) flushAllPendingWithLock() ([]func(), error) {
	s.mu.Lock()
	targets := make(map[string]struct{})
	for t := range s.pendingRevocations {
		targets[t] = struct{}{}
	}
	for t := range s.signOutAllIntents {
		targets[t] = struct{}{}
	}
	s.mu.Unlock()

	var allCancels []func()
	var firstErr error
	for target := range targets {
		cancels, err := s.flushTargetWithLock(target)
		allCancels = append(allCancels, cancels...)
		if err != nil && firstErr == nil {
			firstErr = err
		}
	}
	return allCancels, firstErr
}

func (s *SessionStore) parseExpiry(sess *storedSession) (time.Time, bool) {
	exp, err := time.Parse(time.RFC3339Nano, sess.ExpiresAt)
	if err != nil {
		return time.Time{}, false
	}
	return exp, true
}

func (s *SessionStore) isExpired(sess *storedSession, now time.Time) bool {
	exp, ok := s.parseExpiry(sess)
	if !ok {
		return true
	}
	return !exp.After(now)
}

func (s *SessionStore) removeSessionLocked(id string) bool {
	if _, exists := s.sessions[id]; !exists {
		return false
	}
	delete(s.sessions, id)
	delete(s.lastPersistedSeen, id)
	if s.loadedPath != "" {
		s.addPendingRevocationLocked(s.loadedPath, id)
	}
	return true
}

func (s *SessionStore) stopStreamTimerLocked(ts trackedStream) {
	if ts.timer != nil && ts.timer.Stop() {
		s.timerWG.Done()
	}
}

func (s *SessionStore) collectSessionStreamsLocked(id string) []func() {
	streams, ok := s.activeStreams[id]
	if !ok {
		return nil
	}
	delete(s.activeStreams, id)
	cancels := make([]func(), 0, len(streams))
	for _, ts := range streams {
		s.stopStreamTimerLocked(ts)
		cancels = append(cancels, ts.cancel)
	}
	return cancels
}

func (s *SessionStore) collectAllStreamsLocked() []func() {
	if len(s.activeStreams) == 0 {
		return nil
	}
	var cancels []func()
	for id, streams := range s.activeStreams {
		delete(s.activeStreams, id)
		for _, ts := range streams {
			s.stopStreamTimerLocked(ts)
			cancels = append(cancels, ts.cancel)
		}
	}
	return cancels
}

func invokeCancels(cancels []func()) {
	for _, cancel := range cancels {
		if cancel != nil {
			cancel()
		}
	}
}

func (s *SessionStore) pruneLocked(currentPasswordFingerprint string) []func() {
	now := s.now().UTC()
	var cancels []func()
	for id, sess := range s.sessions {
		if s.isExpired(sess, now) || sess.PasswordFingerprint != currentPasswordFingerprint {
			s.removeSessionLocked(id)
			cancels = append(cancels, s.collectSessionStreamsLocked(id)...)
		}
	}
	for id := range s.activeStreams {
		if _, exists := s.sessions[id]; !exists {
			cancels = append(cancels, s.collectSessionStreamsLocked(id)...)
		}
	}
	return cancels
}

// ActiveStoreReadError returns the active store file's read error if its last load failed.
func (s *SessionStore) ActiveStoreReadError() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.loadedStoreReadErr
}

// HasPendingRevocations reports whether any revocation or Sign out all replacement has not reached disk yet.
func (s *SessionStore) HasPendingRevocations() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.pendingRevocations) > 0 || len(s.signOutAllIntents) > 0
}

// HasSignOutAllNotDurable reports whether a Sign out all intent could not durably write its on-disk marker.
func (s *SessionStore) HasSignOutAllNotDurable() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.signOutAllMarkerFailed) > 0
}

// ListSessions returns active unexpired sessions matching currentPasswordFingerprint, newest lastSeenAt first.
func (s *SessionStore) ListSessions(currentPasswordFingerprint string) []SessionSummary {
	target := s.currentStorePath()
	s.mu.Lock()
	cancels := s.reloadFromDiskLocked(target)
	now := s.now().UTC()
	var out []SessionSummary
	for _, sess := range s.sessions {
		if !s.isExpired(sess, now) && sess.PasswordFingerprint == currentPasswordFingerprint {
			out = append(out, sess.summary())
		}
	}
	s.mu.Unlock()
	invokeCancels(cancels)

	sort.Slice(out, func(i, j int) bool { return sessionSeenBefore(out[j].LastSeenAt, out[i].LastSeenAt) })
	if out == nil {
		out = []SessionSummary{}
	}
	return out
}

// RFC3339Nano omits trailing fractional zeros, so lexical order is not time order.
func sessionSeenBefore(a, b string) bool {
	first, _ := time.Parse(time.RFC3339Nano, a)
	second, _ := time.Parse(time.RFC3339Nano, b)
	return first.Before(second)
}

// CreateSession generates, stores, and durably persists a new session under the shared file lock.
// Fails closed with ErrSessionStoreUnreadable if the store file could not be read.
func (s *SessionStore) CreateSession(currentPasswordFingerprint, userAgent string, https bool) (SessionSummary, string, error) {
	idBytes := make([]byte, 16)
	secretBytes := make([]byte, 32)
	if _, err := rand.Read(idBytes); err != nil {
		return SessionSummary{}, "", err
	}
	if _, err := rand.Read(secretBytes); err != nil {
		return SessionSummary{}, "", err
	}
	id := hex.EncodeToString(idBytes)
	secret := base64.RawURLEncoding.EncodeToString(secretBytes)
	secretSum := sha256.Sum256([]byte(secret))

	target := s.currentStorePath()
	if target == "" {
		s.mu.Lock()
		cancels := s.pruneLocked(currentPasswordFingerprint)
		if len(s.sessions) >= maxActiveSessions {
			var oldest *storedSession
			for _, cand := range s.sessions {
				if oldest == nil || sessionSeenBefore(cand.LastSeenAt, oldest.LastSeenAt) {
					oldest = cand
				}
			}
			if oldest != nil {
				s.removeSessionLocked(oldest.ID)
				cancels = append(cancels, s.collectSessionStreamsLocked(oldest.ID)...)
			}
		}
		now := s.now().UTC()
		nowISO := now.Format(time.RFC3339Nano)
		stored := &storedSession{
			ID:                  id,
			Device:              SummarizeDevice(userAgent),
			CreatedAt:           nowISO,
			LastSeenAt:          nowISO,
			ExpiresAt:           now.Add(s.lifetime).Format(time.RFC3339Nano),
			SecretHash:          hex.EncodeToString(secretSum[:]),
			PasswordFingerprint: currentPasswordFingerprint,
			HTTPS:               https,
			lastPersistedSeen:   now,
		}
		s.sessions[id] = stored
		s.lastPersistedSeen[id] = now
		summary := stored.summary()
		s.mu.Unlock()
		invokeCancels(cancels)
		return summary, id + "." + secret, nil
	}

	var (
		summary SessionSummary
		cancels []func()
	)
	defer func() { invokeCancels(cancels) }()

	s.ioMu.Lock()
	defer s.ioMu.Unlock()

	err := WithSettingsFileLock(target, func(canonical string) error {
		s.mu.Lock()
		defer s.mu.Unlock()

		cancels = append(cancels, s.reloadFromDiskLocked(canonical)...)
		if s.loadedStoreReadErr != nil {
			return s.loadedStoreReadErr
		}
		cancels = append(cancels, s.pruneLocked(currentPasswordFingerprint)...)

		if len(s.sessions) >= maxActiveSessions {
			var oldest *storedSession
			for _, cand := range s.sessions {
				if oldest == nil || sessionSeenBefore(cand.LastSeenAt, oldest.LastSeenAt) {
					oldest = cand
				}
			}
			if oldest != nil {
				s.removeSessionLocked(oldest.ID)
				cancels = append(cancels, s.collectSessionStreamsLocked(oldest.ID)...)
			}
		}

		now := s.now().UTC()
		nowISO := now.Format(time.RFC3339Nano)
		stored := &storedSession{
			ID:                  id,
			Device:              SummarizeDevice(userAgent),
			CreatedAt:           nowISO,
			LastSeenAt:          nowISO,
			ExpiresAt:           now.Add(s.lifetime).Format(time.RFC3339Nano),
			SecretHash:          hex.EncodeToString(secretSum[:]),
			PasswordFingerprint: currentPasswordFingerprint,
			HTTPS:               https,
			lastPersistedSeen:   now,
		}
		s.sessions[id] = stored
		s.addSessionStoreFileLocked(id, canonical)
		flushed := s.pendingRevocationIDsLocked(canonical)

		data, merr := serializeSessions(s.sessions)
		if merr != nil {
			delete(s.sessions, id)
			s.forgetSessionStoreFileLocked(id, canonical)
			return merr
		}
		if werr := writeFileAtomically(canonical, data, credentialFileMode); werr != nil {
			delete(s.sessions, id)
			s.forgetSessionStoreFileLocked(id, canonical)
			return werr
		}
		s.clearPendingRevocationsLocked(canonical, flushed)
		s.lastPersistedSeen[id] = now
		summary = stored.summary()
		return nil
	})
	if err != nil {
		return SessionSummary{}, "", err
	}
	return summary, id + "." + secret, nil
}

// ParseSessionCookie extracts a single valid session cookie for this transport, rejecting duplicates.
func ParseSessionCookie(cookieHeader string, https bool) (id, secret string, ok bool) {
	values := ExtractNamedCookies(cookieHeader, sessionCookieName(https))
	if len(values) != 1 {
		return "", "", false
	}
	m := sessionValuePattern.FindStringSubmatch(values[0])
	if m == nil {
		return "", "", false
	}
	return m[1], m[2], true
}

func (s *SessionStore) persistLastSeen(target, id string, seenAt time.Time) {
	if target == "" {
		return
	}
	var cancels []func()
	defer func() { invokeCancels(cancels) }()

	s.ioMu.Lock()
	defer s.ioMu.Unlock()

	_ = WithSettingsFileLock(target, func(canonical string) error {
		s.mu.Lock()
		defer s.mu.Unlock()
		cancels = append(cancels, s.reloadFromDiskLocked(canonical)...)
		if s.loadedStoreReadErr != nil {
			return s.loadedStoreReadErr
		}
		// Only update if the session STILL exists on disk (never resurrect a session
		// revoked by another daemon instance!).
		sess, exists := s.sessions[id]
		if !exists {
			return nil
		}
		if persisted, err := time.Parse(time.RFC3339Nano, sess.LastSeenAt); err == nil && !seenAt.After(persisted) {
			return nil
		}
		sess.LastSeenAt = seenAt.Format(time.RFC3339Nano)
		sess.lastPersistedSeen = seenAt
		flushed := s.pendingRevocationIDsLocked(canonical)
		data, err := serializeSessions(s.sessions)
		if err != nil {
			return err
		}
		if err := writeFileAtomically(canonical, data, credentialFileMode); err != nil {
			return err
		}
		s.clearPendingRevocationsLocked(canonical, flushed)
		s.lastPersistedSeen[id] = seenAt
		return nil
	})
}

// Both authentication and logout must check the stored transport, not just
// the cookie name. A client can present a value under a different name.
func (s *SessionStore) sessionForCookieLocked(id string, suppliedSum [sha256.Size]byte, https bool) *storedSession {
	candidate, exists := s.sessions[id]
	storedBytes := dummySecretHash
	if exists {
		if decoded, err := hex.DecodeString(candidate.SecretHash); err == nil && len(decoded) == len(suppliedSum) {
			storedBytes = decoded
		}
	}
	matches := subtle.ConstantTimeCompare(suppliedSum[:], storedBytes) == 1
	if !exists || !matches || candidate.HTTPS != https {
		return nil
	}
	return candidate
}

// AuthenticateCookieHeader validates a Cookie header against the live store and currentPasswordFingerprint.
func (s *SessionStore) AuthenticateCookieHeader(cookieHeader, currentPasswordFingerprint string, https bool) (SessionSummary, bool) {
	id, secret, ok := ParseSessionCookie(cookieHeader, https)
	if !ok {
		return SessionSummary{}, false
	}
	suppliedSum := sha256.Sum256([]byte(secret))
	target := s.currentStorePath()

	s.mu.Lock()
	cancels := s.reloadFromDiskLocked(target)
	candidate := s.sessionForCookieLocked(id, suppliedSum, https)
	if candidate == nil {
		s.mu.Unlock()
		invokeCancels(cancels)
		return SessionSummary{}, false
	}

	now := s.now().UTC()
	if s.isExpired(candidate, now) || candidate.PasswordFingerprint != currentPasswordFingerprint {
		s.removeSessionLocked(candidate.ID)
		cancels = append(cancels, s.collectSessionStreamsLocked(candidate.ID)...)
		s.mu.Unlock()
		invokeCancels(cancels)
		if target != "" {
			s.ioMu.Lock()
			moreCancels, _ := s.flushTargetWithLock(target)
			s.ioMu.Unlock()
			invokeCancels(moreCancels)
		}
		return SessionSummary{}, false
	}

	candidate.LastSeenAt = now.Format(time.RFC3339Nano)
	shouldPersistSeen := target != "" && (candidate.lastPersistedSeen.IsZero() || now.Sub(candidate.lastPersistedSeen) >= lastSeenPersistInterval)
	if shouldPersistSeen {
		candidate.lastPersistedSeen = now
		s.lastPersistedSeen[id] = now
	}
	summary := candidate.summary()
	s.mu.Unlock()
	invokeCancels(cancels)

	if shouldPersistSeen {
		s.persistLastSeen(target, id, now)
	}
	return summary, true
}

// TrackStream registers a cancel callback for an open response/SSE stream belonging to sessionID.
// It atomically verifies suppression, reloads live disk state, validates expiry and passwordFingerprint,
// and arms an expiry timer so already-open streams close automatically when the session expires.
// Returns (release, suppressed, ok).
func (s *SessionStore) TrackStream(sessionID, currentPasswordFingerprint string, cancel func()) (release func(), suppressed bool, ok bool) {
	target := s.currentStorePath()
	s.mu.Lock()
	if s.closed || s.suppressed {
		suppressed := s.suppressed
		s.mu.Unlock()
		return nil, suppressed, false
	}
	cancels := s.reloadFromDiskLocked(target)
	sess, exists := s.sessions[sessionID]
	now := s.now().UTC()
	exp, expOK := time.Time{}, false
	if exists {
		exp, expOK = s.parseExpiry(sess)
	}
	fingerprintMismatch := exists && currentPasswordFingerprint != "" && sess.PasswordFingerprint != currentPasswordFingerprint
	if !exists || !expOK || !exp.After(now) || fingerprintMismatch {
		if exists {
			s.removeSessionLocked(sessionID)
		}
		cancels = append(cancels, s.collectSessionStreamsLocked(sessionID)...)
		s.mu.Unlock()
		invokeCancels(cancels)
		if exists && target != "" {
			s.ioMu.Lock()
			moreCancels, _ := s.flushTargetWithLock(target)
			s.ioMu.Unlock()
			invokeCancels(moreCancels)
		}
		return nil, false, false
	}

	remaining := exp.Sub(now)
	s.nextStreamID++
	streamID := s.nextStreamID
	streams, existsMap := s.activeStreams[sessionID]
	if !existsMap {
		streams = make(map[uint64]trackedStream)
		s.activeStreams[sessionID] = streams
	}
	streams[streamID] = trackedStream{
		cancel: cancel,
	}
	s.armStreamExpiryTimerLocked(sessionID, streamID, exp, remaining)
	s.mu.Unlock()
	invokeCancels(cancels)

	var once sync.Once
	return func() {
		once.Do(func() {
			s.mu.Lock()
			if current, exists := s.activeStreams[sessionID]; exists {
				if ts, has := current[streamID]; has {
					s.stopStreamTimerLocked(ts)
					delete(current, streamID)
				}
				if len(current) == 0 {
					delete(s.activeStreams, sessionID)
				}
			}
			s.mu.Unlock()
		})
	}, false, true
}

// DestroyActiveStreams immediately cancels all tracked open remote streams across all sessions.
func (s *SessionStore) DestroyActiveStreams() {
	s.mu.Lock()
	cancels := s.collectAllStreamsLocked()
	s.mu.Unlock()
	invokeCancels(cancels)
}

// Close cancels all active streams, prevents new expiry timers from being armed,
// and waits for any in-flight expiry sweep callbacks to finish before returning.
func (s *SessionStore) Close() {
	s.mu.Lock()
	s.closed = true
	cancels := s.collectAllStreamsLocked()
	s.mu.Unlock()
	invokeCancels(cancels)
	s.timerWG.Wait()
}

func (s *SessionStore) armStreamExpiryTimerLocked(sessionID string, streamID uint64, exp time.Time, delay time.Duration) {
	if s.closed {
		return
	}
	if delay < time.Millisecond {
		delay = time.Millisecond
	}
	streams := s.activeStreams[sessionID]
	ts, exists := streams[streamID]
	if !exists {
		return
	}
	s.timerWG.Add(1)
	ts.timer = time.AfterFunc(delay, func() {
		defer s.timerWG.Done()
		s.mu.Lock()
		if s.closed {
			s.mu.Unlock()
			return
		}
		curStreams, ok := s.activeStreams[sessionID]
		if !ok {
			s.mu.Unlock()
			return
		}
		if _, stillTracked := curStreams[streamID]; !stillTracked {
			s.mu.Unlock()
			return
		}
		now := s.now().UTC()
		if exp.After(now) {
			// Guard against coarse wall-clock / monotonic jitter waking up slightly early.
			s.armStreamExpiryTimerLocked(sessionID, streamID, exp, exp.Sub(now)+time.Millisecond)
			s.mu.Unlock()
			return
		}
		s.mu.Unlock()
		s.SweepExpired()
	})
	streams[streamID] = ts
}

// SweepExpired revokes any expired sessions that still have open streams and cancels those streams.
func (s *SessionStore) SweepExpired() {
	target := s.currentStorePath()
	s.mu.Lock()
	now := s.now().UTC()
	cancels := s.reloadFromDiskLocked(target)
	removedAny := false
	for id := range s.activeStreams {
		sess, exists := s.sessions[id]
		if !exists || s.isExpired(sess, now) {
			if s.removeSessionLocked(id) {
				removedAny = true
			}
			cancels = append(cancels, s.collectSessionStreamsLocked(id)...)
		}
	}
	s.mu.Unlock()
	invokeCancels(cancels)

	if removedAny && target != "" {
		s.ioMu.Lock()
		moreCancels, _ := s.flushTargetWithLock(target)
		s.ioMu.Unlock()
		invokeCancels(moreCancels)
	}
}

// RevokeSession revokes one session across all store files it appeared in and cancels its active streams.
func (s *SessionStore) RevokeSession(id string) (bool, error) {
	target := s.currentStorePath()
	var allCancels []func()
	defer func() { invokeCancels(allCancels) }()

	s.ioMu.Lock()
	defer s.ioMu.Unlock()

	s.mu.Lock()
	allCancels = append(allCancels, s.collectSessionStreamsLocked(id)...)
	var storeFiles []string
	for f := range s.sessionStoreFiles[id] {
		storeFiles = append(storeFiles, f)
	}
	removed := s.removeSessionLocked(id) || len(storeFiles) > 0
	for _, sf := range storeFiles {
		s.addPendingRevocationLocked(sf, id)
	}
	if target != "" {
		s.addPendingRevocationLocked(target, id)
	}
	allCancels = append(allCancels, s.collectSessionStreamsLocked(id)...)
	s.mu.Unlock()

	moreCancels, err := s.flushAllPendingWithLock()
	allCancels = append(allCancels, moreCancels...)
	return removed, err
}

// RevokeFromCookieHeader flushes pending revocations, reloads/recovers the store, and
// resolves + revokes any session matching cookieHeader in one locked store operation.
// Returns an error if the store remains unreadable or persistence fails, preventing logout
// from reporting success while a persisted session remains valid.
func (s *SessionStore) RevokeFromCookieHeader(cookieHeader, currentPasswordFingerprint string, https bool) error {
	target := s.currentStorePath()
	id, secret, validCookie := ParseSessionCookie(cookieHeader, https)

	if target == "" {
		s.mu.Lock()
		var cancels []func()
		if validCookie && currentPasswordFingerprint != "" {
			suppliedSum := sha256.Sum256([]byte(secret))
			candidate := s.sessionForCookieLocked(id, suppliedSum, https)
			if candidate != nil && candidate.PasswordFingerprint == currentPasswordFingerprint {
				s.removeSessionLocked(id)
				cancels = append(cancels, s.collectSessionStreamsLocked(id)...)
			}
		}
		s.mu.Unlock()
		invokeCancels(cancels)
		return nil
	}

	var allCancels []func()
	defer func() { invokeCancels(allCancels) }()

	s.ioMu.Lock()
	defer s.ioMu.Unlock()

	flushedCancels, flushErr := s.flushAllPendingWithLock()
	allCancels = append(allCancels, flushedCancels...)
	if flushErr != nil {
		return flushErr
	}

	err := WithSettingsFileLock(target, func(canonical string) error {
		s.mu.Lock()
		defer s.mu.Unlock()

		allCancels = append(allCancels, s.reloadFromDiskLocked(canonical)...)
		if s.loadedStoreReadErr != nil {
			return s.loadedStoreReadErr
		}
		if !validCookie || currentPasswordFingerprint == "" {
			return nil
		}
		suppliedSum := sha256.Sum256([]byte(secret))
		candidate := s.sessionForCookieLocked(id, suppliedSum, https)
		if candidate == nil || candidate.PasswordFingerprint != currentPasswordFingerprint {
			return nil
		}

		s.removeSessionLocked(id)
		allCancels = append(allCancels, s.collectSessionStreamsLocked(id)...)
		flushed := s.pendingRevocationIDsLocked(canonical)
		data, merr := serializeSessions(s.sessions)
		if merr != nil {
			return merr
		}
		if werr := writeFileAtomically(canonical, data, credentialFileMode); werr != nil {
			return werr
		}
		s.clearPendingRevocationsLocked(canonical, flushed)
		return nil
	})
	return err
}

// RevokeAll revokes every session and replaces any unreadable store file with an empty list (#2377, #2398).
func (s *SessionStore) RevokeAll() error {
	target := s.currentStorePath()
	// Invoke all stream cancel callbacks AFTER s.ioMu is released (LIFO defer order) so a
	// re-entrant callback calling FlushPendingRevocations or another store op cannot deadlock.
	var allCancels []func()
	defer func() { invokeCancels(allCancels) }()

	s.ioMu.Lock()
	defer s.ioMu.Unlock()

	s.mu.Lock()
	allCancels = append(allCancels, s.collectAllStreamsLocked()...)
	if target != "" {
		allCancels = append(allCancels, s.reloadFromDiskLocked(target)...)
		// Always record a sign-out-all intent when the store is unreadable or has a marker,
		// AND revoke all sessions across current + previously tracked files.
		if s.loadedStoreReadErr != nil {
			s.signOutAllIntents[target] = struct{}{}
		}
	}
	for id := range s.sessions {
		s.removeSessionLocked(id)
	}
	for id, files := range s.sessionStoreFiles {
		for sf := range files {
			s.addPendingRevocationLocked(sf, id)
		}
	}
	allCancels = append(allCancels, s.collectAllStreamsLocked()...)
	s.mu.Unlock()

	// For a readable target with zero sessions in memory (e.g. another daemon created sessions),
	// still replace target with [] under lock so RevokeAll revokes all sessions across instances!
	var firstErr error
	if target != "" {
		s.mu.Lock()
		_, hasIntent := s.signOutAllIntents[target]
		s.mu.Unlock()
		if !hasIntent {
			if s.onBeforeRevokeAllLock != nil {
				s.onBeforeRevokeAllLock()
			}
			err := WithSettingsFileLock(target, func(canonical string) error {
				s.mu.Lock()
				// Always collect any late streams registered before the wipe even if a
				// durability/dir-sync error is returned after replacing sessions.json.
				defer func() {
					allCancels = append(allCancels, s.collectAllStreamsLocked()...)
					s.mu.Unlock()
				}()
				if _, _, rerr := readStoredSessions(canonical); rerr != nil {
					s.signOutAllIntents[target] = struct{}{}
					return s.replaceUnreadableStoreFileLocked(target, canonical)
				}
				if werr := writeFileAtomically(canonical, []byte("[]"), credentialFileMode); werr != nil {
					return werr
				}
				delete(s.pendingRevocations, target)
				delete(s.pendingRevocations, canonical)
				for id := range s.sessionStoreFiles {
					s.forgetSessionStoreFileLocked(id, target)
					s.forgetSessionStoreFileLocked(id, canonical)
				}
				s.sessions = make(map[string]*storedSession)
				s.loadedStoreReadErr = nil
				return nil
			})
			if err != nil {
				firstErr = err
			}
		}
	}

	moreCancels, flushErr := s.flushAllPendingWithLock()
	allCancels = append(allCancels, moreCancels...)
	if firstErr != nil {
		return firstErr
	}
	return flushErr
}

// FlushPendingRevocations retries any pending session revocations or Sign out all replacements.
func (s *SessionStore) FlushPendingRevocations() error {
	var cancels []func()
	defer func() { invokeCancels(cancels) }()
	s.ioMu.Lock()
	defer s.ioMu.Unlock()
	var err error
	cancels, err = s.flushAllPendingWithLock()
	return err
}

func filterRecent(times []time.Time, cutoff time.Time) []time.Time {
	if len(times) == 0 {
		return nil
	}
	out := times[:0]
	for _, ts := range times {
		if ts.After(cutoff) {
			out = append(out, ts)
		}
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

// ReserveLoginAttempt synchronously reserves per-IP and global rate-limit capacity before
// body read or scrypt verification so concurrent bursts cannot bypass either limit.
func (s *SessionStore) ReserveLoginAttempt(clientKey string) (finalize func(LoginOutcome), retryAfterSeconds int, allowed bool) {
	s.mu.Lock()
	defer s.mu.Unlock()

	now := s.now()
	cutoff := now.Add(-s.window)

	s.failedGlobal = filterRecent(s.failedGlobal, cutoff)
	for key, history := range s.failedByClient {
		recent := filterRecent(history, cutoff)
		if len(recent) > 0 {
			s.failedByClient[key] = recent
		} else {
			delete(s.failedByClient, key)
		}
	}
	recentClient := s.failedByClient[clientKey]

	if len(recentClient)+len(s.inFlightClient[clientKey]) >= s.maxAttempts {
		retry := 1
		if len(recentClient) > 0 {
			rem := recentClient[0].Add(s.window).Sub(now).Seconds()
			if r := int(math.Ceil(rem)); r > 1 {
				retry = r
			}
		}
		return nil, retry, false
	}

	if len(s.failedGlobal)+len(s.inFlightGlobal) >= s.maxGlobalAttempts {
		retry := 1
		if len(s.failedGlobal) > 0 {
			rem := s.failedGlobal[0].Add(s.window).Sub(now).Seconds()
			if r := int(math.Ceil(rem)); r > 1 {
				retry = r
			}
		}
		return nil, retry, false
	}

	s.nextAttemptID++
	attemptID := s.nextAttemptID
	s.inFlightGlobal[attemptID] = struct{}{}
	clientSet, ok := s.inFlightClient[clientKey]
	if !ok {
		clientSet = make(map[uint64]struct{})
		s.inFlightClient[clientKey] = clientSet
	}
	clientSet[attemptID] = struct{}{}

	var once sync.Once
	finalize = func(outcome LoginOutcome) {
		once.Do(func() {
			s.mu.Lock()
			defer s.mu.Unlock()
			delete(s.inFlightGlobal, attemptID)
			if set, ok := s.inFlightClient[clientKey]; ok {
				delete(set, attemptID)
				if len(set) == 0 {
					delete(s.inFlightClient, clientKey)
				}
			}
			switch outcome {
			case LoginFailed:
				now := s.now()
				cutoff := now.Add(-s.window)
				rc := filterRecent(s.failedByClient[clientKey], cutoff)
				rc = append(rc, now)
				s.failedByClient[clientKey] = rc
				s.failedGlobal = filterRecent(s.failedGlobal, cutoff)
				s.failedGlobal = append(s.failedGlobal, now)
			case LoginSucceeded:
				delete(s.failedByClient, clientKey)
			}
		})
	}
	return finalize, 0, true
}
