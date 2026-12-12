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
)

const (
	sessionLifetime          = 30 * 24 * time.Hour
	defaultRateLimitWindow   = 15 * time.Minute
	defaultMaxAttemptsPerIP  = 5
	defaultMaxGlobalAttempts = 20
	maxActiveSessions        = 64
	lastSeenPersistInterval  = 30 * time.Second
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
	MaxAttempts       int
	MaxGlobalAttempts int
	Window            time.Duration
}

// SessionStore manages persistent remote-access sessions, rate limiting, fail-closed
// unreadable-store protection, and active SSE/stream revocation cancellation.
type SessionStore struct {
	mu                sync.Mutex
	storePath         func() string
	now               func() time.Time
	maxAttempts       int
	maxGlobalAttempts int
	window            time.Duration

	loadedPath             string
	loadedStoreReadErr     error
	sessions               map[string]*storedSession
	pendingRevocations     map[string]map[string]struct{}
	sessionStoreFiles      map[string]map[string]struct{}
	signOutAllIntents      map[string]struct{}
	signOutAllMarkersRead  map[string]struct{}
	signOutAllMarkerFailed map[string]struct{}

	nextStreamID  uint64
	activeStreams map[string]map[uint64]func()

	nextAttemptID  uint64
	failedByClient map[string][]time.Time
	failedGlobal   []time.Time
	inFlightClient map[string]map[uint64]struct{}
	inFlightGlobal map[uint64]struct{}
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
		maxAttempts:            o.MaxAttempts,
		maxGlobalAttempts:      o.MaxGlobalAttempts,
		window:                 o.Window,
		sessions:               make(map[string]*storedSession),
		pendingRevocations:     make(map[string]map[string]struct{}),
		sessionStoreFiles:      make(map[string]map[string]struct{}),
		signOutAllIntents:      make(map[string]struct{}),
		signOutAllMarkersRead:  make(map[string]struct{}),
		signOutAllMarkerFailed: make(map[string]struct{}),
		activeStreams:          make(map[string]map[uint64]func()),
		failedByClient:         make(map[string][]time.Time),
		inFlightClient:         make(map[string]map[uint64]struct{}),
		inFlightGlobal:         make(map[uint64]struct{}),
	}
}

func signOutAllMarkerPath(target string) string {
	return target + ".sign-out-all"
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
	return s.storePath()
}

// ensureLoadedLocked loads or reloads the active sessions file (retrying if the last load failed).
func (s *SessionStore) ensureLoadedLocked() {
	target := s.currentStorePath()
	if target == "" {
		return
	}
	if s.loadedPath == target && s.loadedStoreReadErr == nil {
		return
	}

	if _, read := s.signOutAllMarkersRead[target]; !read {
		hasMarker, err := hasSignOutAllMarker(target)
		if err != nil {
			s.sessions = make(map[string]*storedSession)
			s.loadedPath = target
			s.loadedStoreReadErr = err
			return
		}
		if hasMarker {
			s.signOutAllIntents[target] = struct{}{}
		}
		s.signOutAllMarkersRead[target] = struct{}{}
	}

	loaded, _, readErr := readStoredSessions(target)
	if readErr != nil {
		s.sessions = make(map[string]*storedSession)
		s.loadedPath = target
		s.loadedStoreReadErr = readErr
		return
	}
	if _, intent := s.signOutAllIntents[target]; intent {
		s.sessions = make(map[string]*storedSession)
		s.loadedPath = target
		s.loadedStoreReadErr = ErrSessionStoreUnreadable
		return
	}
	if loaded == nil {
		loaded = make(map[string]*storedSession)
	}
	for id := range s.pendingRevocations[target] {
		delete(loaded, id)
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
		})
	}
	sort.Slice(list, func(i, j int) bool { return list[i].ID < list[j].ID })
	return json.Marshal(list)
}

func (s *SessionStore) persistLocked() error {
	target := s.loadedPath
	if target == "" {
		return nil
	}
	if s.loadedStoreReadErr != nil {
		return s.loadedStoreReadErr
	}
	data, err := serializeSessions(s.sessions)
	if err != nil {
		return err
	}
	var flushed []string
	for id := range s.pendingRevocations[target] {
		flushed = append(flushed, id)
	}
	if err := writeFileAtomically(target, data, credentialFileMode); err != nil {
		return err
	}
	s.clearPendingRevocationsLocked(target, flushed)
	return nil
}

func (s *SessionStore) rewriteStoreFileFromDiskLocked(target string) error {
	stored, exists, err := readStoredSessions(target)
	if err != nil {
		return err
	}
	var revoked []string
	for id := range s.pendingRevocations[target] {
		revoked = append(revoked, id)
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
			if werr := writeFileAtomically(target, data, credentialFileMode); werr != nil {
				return werr
			}
		}
	}
	s.clearPendingRevocationsLocked(target, revoked)
	return nil
}

func (s *SessionStore) replaceUnreadableStoreFileLocked(target string) error {
	if _, ok := s.signOutAllIntents[target]; !ok {
		return nil
	}
	marker := signOutAllMarkerPath(target)
	if err := writeFileAtomically(marker, nil, credentialFileMode); err != nil {
		s.signOutAllMarkerFailed[target] = struct{}{}
	} else {
		_ = syncDirectory(filepath.Dir(marker))
		delete(s.signOutAllMarkerFailed, target)
	}
	if err := writeFileAtomically(target, []byte("[]"), credentialFileMode); err != nil {
		return err
	}
	if err := syncDirectory(filepath.Dir(target)); err != nil {
		return err
	}
	if err := os.Remove(marker); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	_ = syncDirectory(filepath.Dir(marker))
	delete(s.signOutAllIntents, target)
	delete(s.signOutAllMarkerFailed, target)
	delete(s.pendingRevocations, target)
	for id := range s.sessionStoreFiles {
		s.forgetSessionStoreFileLocked(id, target)
	}
	if s.loadedPath == target {
		s.loadedStoreReadErr = nil
	}
	return nil
}

func (s *SessionStore) writePendingRevocationsLocked() error {
	targets := make(map[string]struct{})
	for t := range s.pendingRevocations {
		targets[t] = struct{}{}
	}
	for t := range s.signOutAllIntents {
		targets[t] = struct{}{}
	}
	var firstErr error
	for target := range targets {
		var err error
		if _, intent := s.signOutAllIntents[target]; intent {
			err = s.replaceUnreadableStoreFileLocked(target)
		} else if target == s.loadedPath && s.loadedStoreReadErr == nil {
			err = s.persistLocked()
		} else {
			err = s.rewriteStoreFileFromDiskLocked(target)
		}
		if err != nil && firstErr == nil {
			firstErr = err
		}
	}
	return firstErr
}

func (s *SessionStore) isExpired(sess *storedSession, now time.Time) bool {
	exp, err := time.Parse(time.RFC3339Nano, sess.ExpiresAt)
	if err != nil {
		return true
	}
	return !exp.After(now)
}

func (s *SessionStore) removeSessionLocked(id string) bool {
	if _, exists := s.sessions[id]; !exists {
		return false
	}
	delete(s.sessions, id)
	if s.loadedPath != "" {
		s.addPendingRevocationLocked(s.loadedPath, id)
	}
	return true
}

func (s *SessionStore) collectSessionStreamsLocked(id string) []func() {
	streams, ok := s.activeStreams[id]
	if !ok {
		return nil
	}
	delete(s.activeStreams, id)
	cancels := make([]func(), 0, len(streams))
	for _, cancel := range streams {
		cancels = append(cancels, cancel)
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
		for _, cancel := range streams {
			cancels = append(cancels, cancel)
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

// HasSignOutAllNotDurable reports whether a Sign out all intent could not write its on-disk marker.
func (s *SessionStore) HasSignOutAllNotDurable() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.signOutAllMarkerFailed) > 0
}

// ListSessions returns active unexpired sessions matching currentPasswordFingerprint, newest lastSeenAt first.
func (s *SessionStore) ListSessions(currentPasswordFingerprint string) []SessionSummary {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.ensureLoadedLocked()
	now := s.now().UTC()
	var out []SessionSummary
	for _, sess := range s.sessions {
		if !s.isExpired(sess, now) && sess.PasswordFingerprint == currentPasswordFingerprint {
			out = append(out, sess.summary())
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].LastSeenAt > out[j].LastSeenAt })
	if out == nil {
		out = []SessionSummary{}
	}
	return out
}

// CreateSession generates, stores, and persists a new session.
// Fails closed with ErrSessionStoreUnreadable if the store file could not be read.
func (s *SessionStore) CreateSession(currentPasswordFingerprint, userAgent string) (SessionSummary, string, error) {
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

	s.mu.Lock()
	s.ensureLoadedLocked()
	if s.loadedStoreReadErr != nil {
		err := s.loadedStoreReadErr
		s.mu.Unlock()
		return SessionSummary{}, "", err
	}
	cancels := s.pruneLocked(currentPasswordFingerprint)

	if len(s.sessions) >= maxActiveSessions {
		var oldest *storedSession
		for _, cand := range s.sessions {
			if oldest == nil || cand.LastSeenAt < oldest.LastSeenAt {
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
		ExpiresAt:           now.Add(sessionLifetime).Format(time.RFC3339Nano),
		SecretHash:          hex.EncodeToString(secretSum[:]),
		PasswordFingerprint: currentPasswordFingerprint,
		lastPersistedSeen:   now,
	}
	s.sessions[id] = stored
	if s.loadedPath != "" {
		s.addSessionStoreFileLocked(id, s.loadedPath)
	}
	err := s.persistLocked()
	summary := stored.summary()
	if err != nil {
		// Roll back in-memory addition if persistence failed so we never issue an unpersisted cookie.
		delete(s.sessions, id)
		if s.loadedPath != "" {
			s.forgetSessionStoreFileLocked(id, s.loadedPath)
		}
	}
	s.mu.Unlock()

	invokeCancels(cancels)
	if err != nil {
		return SessionSummary{}, "", err
	}
	return summary, id + "." + secret, nil
}

// ParseSessionCookie extracts a single valid wgse_session cookie value, rejecting duplicates.
func ParseSessionCookie(cookieHeader string) (id, secret string, ok bool) {
	values := ExtractNamedCookies(cookieHeader, RemoteSessionCookie)
	if len(values) != 1 {
		return "", "", false
	}
	m := sessionValuePattern.FindStringSubmatch(values[0])
	if m == nil {
		return "", "", false
	}
	return m[1], m[2], true
}

// AuthenticateCookieHeader validates a Cookie header against stored sessions and currentPasswordFingerprint.
func (s *SessionStore) AuthenticateCookieHeader(cookieHeader, currentPasswordFingerprint string) (SessionSummary, bool) {
	id, secret, ok := ParseSessionCookie(cookieHeader)
	if !ok {
		return SessionSummary{}, false
	}
	suppliedSum := sha256.Sum256([]byte(secret))

	s.mu.Lock()
	s.ensureLoadedLocked()
	candidate, exists := s.sessions[id]
	storedBytes := dummySecretHash
	if exists {
		if decoded, err := hex.DecodeString(candidate.SecretHash); err == nil && len(decoded) == len(suppliedSum) {
			storedBytes = decoded
		}
	}
	matches := subtle.ConstantTimeCompare(suppliedSum[:], storedBytes) == 1
	if !exists || !matches {
		s.mu.Unlock()
		return SessionSummary{}, false
	}

	now := s.now().UTC()
	if s.isExpired(candidate, now) || candidate.PasswordFingerprint != currentPasswordFingerprint {
		s.removeSessionLocked(candidate.ID)
		cancels := s.collectSessionStreamsLocked(candidate.ID)
		_ = s.persistLocked()
		s.mu.Unlock()
		invokeCancels(cancels)
		return SessionSummary{}, false
	}

	candidate.LastSeenAt = now.Format(time.RFC3339Nano)
	if candidate.lastPersistedSeen.IsZero() || now.Sub(candidate.lastPersistedSeen) >= lastSeenPersistInterval {
		candidate.lastPersistedSeen = now
		_ = s.persistLocked()
	}
	summary := candidate.summary()
	s.mu.Unlock()
	return summary, true
}

// TrackStream registers a cancel callback for an open response/SSE stream belonging to sessionID.
// Returns (release, true) while the session is active, or (nil, false) if revoked/expired.
func (s *SessionStore) TrackStream(sessionID string, cancel func()) (release func(), ok bool) {
	s.mu.Lock()
	sess, exists := s.sessions[sessionID]
	now := s.now().UTC()
	if !exists || s.isExpired(sess, now) {
		if exists {
			s.removeSessionLocked(sessionID)
			_ = s.persistLocked()
		}
		cancels := s.collectSessionStreamsLocked(sessionID)
		s.mu.Unlock()
		invokeCancels(cancels)
		return nil, false
	}

	s.nextStreamID++
	streamID := s.nextStreamID
	streams, existsMap := s.activeStreams[sessionID]
	if !existsMap {
		streams = make(map[uint64]func())
		s.activeStreams[sessionID] = streams
	}
	streams[streamID] = cancel
	s.mu.Unlock()

	var once sync.Once
	return func() {
		once.Do(func() {
			s.mu.Lock()
			if current, ok := s.activeStreams[sessionID]; ok {
				delete(current, streamID)
				if len(current) == 0 {
					delete(s.activeStreams, sessionID)
				}
			}
			s.mu.Unlock()
		})
	}, true
}

// DestroyActiveStreams immediately cancels all tracked open remote streams across all sessions.
func (s *SessionStore) DestroyActiveStreams() {
	s.mu.Lock()
	cancels := s.collectAllStreamsLocked()
	s.mu.Unlock()
	invokeCancels(cancels)
}

// SweepExpired revokes any expired sessions that still have open streams and cancels those streams.
func (s *SessionStore) SweepExpired() {
	s.mu.Lock()
	now := s.now().UTC()
	var cancels []func()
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
	if removedAny {
		_ = s.persistLocked()
	}
	s.mu.Unlock()
	invokeCancels(cancels)
}

// RevokeSession revokes one session across all store files it appeared in and cancels its active streams.
func (s *SessionStore) RevokeSession(id string) (bool, error) {
	s.mu.Lock()
	cancels := s.collectSessionStreamsLocked(id)
	s.ensureLoadedLocked()
	var storeFiles []string
	for f := range s.sessionStoreFiles[id] {
		storeFiles = append(storeFiles, f)
	}
	removed := s.removeSessionLocked(id) || len(storeFiles) > 0
	for _, sf := range storeFiles {
		s.addPendingRevocationLocked(sf, id)
	}
	if s.loadedPath != "" && s.loadedStoreReadErr != nil {
		s.addPendingRevocationLocked(s.loadedPath, id)
	}
	cancels = append(cancels, s.collectSessionStreamsLocked(id)...)
	err := s.writePendingRevocationsLocked()
	s.mu.Unlock()

	invokeCancels(cancels)
	return removed, err
}

// RevokeAll revokes every session and replaces any unreadable store file with an empty list (#2377, #2398).
func (s *SessionStore) RevokeAll() error {
	s.mu.Lock()
	cancels := s.collectAllStreamsLocked()
	s.ensureLoadedLocked()
	if s.loadedPath != "" && s.loadedStoreReadErr != nil {
		s.signOutAllIntents[s.loadedPath] = struct{}{}
	}
	for id := range s.sessions {
		s.removeSessionLocked(id)
	}
	for id, files := range s.sessionStoreFiles {
		for sf := range files {
			s.addPendingRevocationLocked(sf, id)
		}
	}
	cancels = append(cancels, s.collectAllStreamsLocked()...)
	err := s.writePendingRevocationsLocked()
	s.mu.Unlock()

	invokeCancels(cancels)
	return err
}

// FlushPendingRevocations retries any pending session revocations or Sign out all replacements.
func (s *SessionStore) FlushPendingRevocations() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.ensureLoadedLocked()
	return s.writePendingRevocationsLocked()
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
	recentClient := filterRecent(s.failedByClient[clientKey], cutoff)
	if len(recentClient) > 0 {
		s.failedByClient[clientKey] = recentClient
	} else {
		delete(s.failedByClient, clientKey)
	}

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
