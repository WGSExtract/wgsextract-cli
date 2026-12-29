package viewer

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	// DefaultMaxImplicitReadBytes is the 32 MiB whole-file / open-ended / suffix read cap.
	DefaultMaxImplicitReadBytes int64 = 32 << 20
	// DefaultIdleLifetime is the 1-hour idle TTL for viewer sessions.
	DefaultIdleLifetime = time.Hour
	// MaxSessions bounds concurrent active viewer sessions.
	MaxSessions = 8
	// StreamChunkBytes is the 64 KiB backpressure chunk size for streaming viewer ranges.
	StreamChunkBytes = 64 << 10
)

var (
	localDataPathRe   = regexp.MustCompile(`^/viewer-data/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)$`)
	localCfastaPathRe = regexp.MustCompile(`^/viewer-cfasta/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)$`)
	byteRangeRe       = regexp.MustCompile(`^bytes=([0-9]*)-([0-9]*)$`)
)

// ByteRange represents a validated HTTP byte range.
type ByteRange struct {
	Start   int64
	End     int64
	Partial bool
}

// ParseByteRange parses a single HTTP Range header for viewer byte-range streaming.
// Explicit closed bounds (bytes=start-end) are allowed for any size because they stream with backpressure;
// un-ranged GETs, open-ended ranges (bytes=start-), and suffix ranges (bytes=-N) are capped by maxImplicitBytes.
func ParseByteRange(header string, size int64, bodyless bool, maxImplicitBytes int64) (ByteRange, bool) {
	if size < 0 {
		return ByteRange{}, false
	}
	if header == "" {
		if bodyless || maxImplicitBytes <= 0 || size <= maxImplicitBytes {
			return ByteRange{Start: 0, End: size - 1, Partial: false}, true
		}
		return ByteRange{}, false
	}
	m := byteRangeRe.FindStringSubmatch(header)
	if m == nil || (m[1] == "" && m[2] == "") || size == 0 {
		return ByteRange{}, false
	}
	var (
		hasFirst, hasLast bool
		first, last       int64
		err               error
	)
	if m[1] != "" {
		first, err = strconv.ParseInt(m[1], 10, 64)
		if err != nil || first < 0 || first > MaxSafeJSInteger {
			return ByteRange{}, false
		}
		hasFirst = true
	}
	if m[2] != "" {
		last, err = strconv.ParseInt(m[2], 10, 64)
		if err != nil || last < 0 || last > MaxSafeJSInteger {
			return ByteRange{}, false
		}
		hasLast = true
	}

	var start, end int64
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
		if last == 0 {
			return ByteRange{}, false
		}
		start = size - last
		if start < 0 {
			start = 0
		}
		end = size - 1
	}

	if start < 0 || start > end || start >= size {
		return ByteRange{}, false
	}
	explicitBounds := hasFirst && hasLast
	if !explicitBounds && maxImplicitBytes > 0 && (end-start+1) > maxImplicitBytes {
		return ByteRange{}, false
	}
	return ByteRange{Start: start, End: end, Partial: true}, true
}

type grantedFile struct {
	revision           fileRevision
	path               string
	id                 confined.ObjectID
	size               int64
	mtimeNs            int64
	ctimeNs            int64
	reference          bool
	rootID             dirIdentity
	hasRootID          bool
	approvedOnlineOnly bool
	trackPath          PathAuthorizer
}

type fileGrant struct {
	id              string
	token           string
	rootKey         string
	touched         time.Time
	files           map[string]grantedFile
	trackPath       PathAuthorizer
	rsidIndex       *RsidIndex
	reference       map[string]int64
	referenceFasta  string
	checkOnlineOnly OnlineOnlyFunc
}

// GrantOptions configures FileStore.GrantWithOptions.
type GrantOptions struct {
	ReferenceFiles     []string
	Roots              []string
	RootKey            string
	TrackFiles         []string
	RsidIndex          *RsidIndex
	Reference          map[string]int64
	ReferenceFasta     string
	TrackPath          PathAuthorizer
	ApprovedOnlineOnly []string
	CheckOnlineOnly    OnlineOnlyFunc
	VerifyTrack        TrackVerifier
}

// TrackVerifier checks the open track file that is about to be granted. It runs once:
// later reads only require the granted file to be unchanged.
type TrackVerifier func(ctx context.Context, canonical string, f *os.File, meta confined.FileMeta) error

// GrantResult holds the newly created session ID, viewer header credential, and opaque file URLs.
type GrantResult struct {
	ID      string
	Headers map[string]string
	URLs    map[string]string
}

// FileStore manages revocable, scoped local viewer file grants and streams byte ranges safely.
type FileStore struct {
	mu       sync.Mutex
	order    []string
	sessions map[string]*fileGrant
	onRead   func(ByteRead)
	now      func() time.Time
}

// NewFileStore creates a new FileStore with an optional read observation hook.
func NewFileStore(onRead func(ByteRead)) *FileStore {
	return &FileStore{
		sessions: make(map[string]*fileGrant),
		onRead:   onRead,
		now:      time.Now,
	}
}

func randomBase64URL(numBytes int) (string, error) {
	b := make([]byte, numBytes)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(b), nil
}

func buildExactApprovedSet(paths []string) map[string]struct{} {
	if len(paths) == 0 {
		return nil
	}
	approved := make(map[string]struct{}, len(paths)*2)
	for _, p := range paths {
		if p == "" {
			continue
		}
		approved[p] = struct{}{}
		cleaned := filepath.Clean(p)
		approved[cleaned] = struct{}{}
		if canonical, err := canonicalPathNoRecall(cleaned); err == nil && canonical != "" {
			approved[canonical] = struct{}{}
		}
	}
	return approved
}

func isPathApprovedOnlineOnly(approved map[string]struct{}, file string) bool {
	if len(approved) == 0 {
		return false
	}
	if _, ok := approved[file]; ok {
		return true
	}
	cleaned := filepath.Clean(file)
	if _, ok := approved[cleaned]; ok {
		return true
	}
	if canonical, err := canonicalPathNoRecall(cleaned); err == nil && canonical != "" {
		_, ok := approved[canonical]
		return ok
	}
	return false
}

func mapViewerOpenError(err error, filePath string) error {
	if err == nil {
		return nil
	}
	if errors.Is(err, confined.ErrOnlineOnly) {
		return &auth.HTTPError{
			Status:  http.StatusConflict,
			Message: fmt.Sprintf("Make %s available on this device first.", filepath.Base(filePath)),
			Code:    "file_online_only",
		}
	}
	if errors.Is(err, confined.ErrFileBusy) {
		return &auth.HTTPError{
			Status:  http.StatusConflict,
			Message: "Viewer file is busy; close writers and retry.",
			Code:    "file_changed",
		}
	}
	var herr *auth.HTTPError
	if errors.As(err, &herr) && herr != nil {
		return herr
	}
	var mp *MissingPathError
	if errors.As(err, &mp) && mp != nil {
		return mp
	}
	if IsMissingViewerPath(err) {
		return &MissingPathError{Status: http.StatusNotFound, Message: "Viewer file not found."}
	}
	if errors.Is(err, confined.ErrNotRegular) {
		return &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer paths must be regular files."}
	}
	return &auth.HTTPError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
}

// Grant validates and pins all reference files (against roots) and track files (against trackPath)
// and returns opaque /viewer-data/{sessionID}/{fileID} URLs with a session-scoped viewer token.
func (fs *FileStore) Grant(
	referenceFiles []string,
	roots []string,
	rootKey string,
	trackFiles []string,
	rsidIndex *RsidIndex,
	trackPath PathAuthorizer,
) (*GrantResult, error) {
	return fs.GrantWithOptions(context.Background(), GrantOptions{
		ReferenceFiles: referenceFiles,
		Roots:          roots,
		RootKey:        rootKey,
		TrackFiles:     trackFiles,
		RsidIndex:      rsidIndex,
		TrackPath:      trackPath,
	})
}

// GrantWithOptions validates and pins reference and track files with exact-file online-only
// approvals, pinned reference-directory identity, and strict share mode on Windows.
func (fs *FileStore) GrantWithOptions(ctx context.Context, opts GrantOptions) (*GrantResult, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	trackPath := opts.TrackPath
	if trackPath == nil {
		trackPath = LocalViewerPath
	}
	checkOnlineOnly := opts.CheckOnlineOnly
	if checkOnlineOnly == nil {
		checkOnlineOnly = dataless.IsOnlineOnlyPath
	}
	approvedSet := buildExactApprovedSet(opts.ApprovedOnlineOnly)

	type pendingFile struct {
		path      string
		reference bool
	}
	seen := make(map[string]struct{}, len(opts.ReferenceFiles)+len(opts.TrackFiles))
	var grantList []pendingFile
	for _, f := range opts.ReferenceFiles {
		if _, dup := seen[f]; dup {
			continue
		}
		seen[f] = struct{}{}
		grantList = append(grantList, pendingFile{path: f, reference: true})
	}
	for _, f := range opts.TrackFiles {
		if _, dup := seen[f]; dup {
			continue
		}
		seen[f] = struct{}{}
		grantList = append(grantList, pendingFile{path: f, reference: false})
	}

	id, err := randomBase64URL(24)
	if err != nil {
		return nil, err
	}
	token, err := randomBase64URL(32)
	if err != nil {
		return nil, err
	}

	entries := make(map[string]grantedFile, len(grantList))
	urls := make(map[string]string, len(grantList))
	for _, item := range grantList {
		approved := isPathApprovedOnlineOnly(approvedSet, item.path)
		var vf *verifiedFile
		if item.reference {
			vf, err = openGuardedViewerFile(ctx, item.path, opts.Roots, true, approved, checkOnlineOnly, nil)
		} else {
			vf, err = openLocalViewerFile(ctx, item.path, trackPath, true, approved, checkOnlineOnly)
		}
		if err == nil && !item.reference && opts.VerifyTrack != nil {
			err = opts.VerifyTrack(ctx, vf.canonical, vf.file, vf.meta)
			if err != nil {
				_ = vf.Close()
			}
		}
		if err != nil {
			return nil, mapViewerOpenError(err, item.path)
		}
		revision, revisionErr := readGrantedFileRevision(vf.file, vf.meta, approved)
		_ = vf.Close()
		if revisionErr != nil {
			return nil, mapViewerRevisionError(revisionErr, vf.canonical)
		}

		fileID, rerr := randomBase64URL(24)
		if rerr != nil {
			return nil, rerr
		}
		entries[fileID] = grantedFile{
			revision:           revision,
			path:               item.path,
			id:                 vf.meta.ObjectID(),
			size:               vf.meta.Size,
			mtimeNs:            vf.meta.MtimeNs,
			ctimeNs:            vf.meta.CtimeNs,
			reference:          item.reference,
			rootID:             vf.rootID,
			hasRootID:          vf.hasRootID,
			approvedOnlineOnly: approved,
		}
		urls[item.path] = "/viewer-data/" + id + "/" + fileID
	}

	fs.mu.Lock()
	defer fs.mu.Unlock()
	fs.expireLocked()
	for len(fs.sessions) >= MaxSessions && len(fs.order) > 0 {
		oldest := fs.order[0]
		fs.order = fs.order[1:]
		delete(fs.sessions, oldest)
	}
	var refCopy map[string]int64
	if len(opts.Reference) > 0 {
		refCopy = make(map[string]int64, len(opts.Reference))
		for k, v := range opts.Reference {
			refCopy[k] = v
		}
	}
	fs.sessions[id] = &fileGrant{
		id:              id,
		token:           token,
		rootKey:         opts.RootKey,
		touched:         fs.now(),
		files:           entries,
		trackPath:       trackPath,
		rsidIndex:       opts.RsidIndex,
		reference:       refCopy,
		referenceFasta:  opts.ReferenceFasta,
		checkOnlineOnly: checkOnlineOnly,
	}
	fs.order = append(fs.order, id)

	return &GrantResult{
		ID:      id,
		Headers: map[string]string{strings.ToLower(TokenHeader): token},
		URLs:    urls,
	}, nil
}

// ReferenceFor returns a copy of the reference contig lengths recorded for a live viewer session.
func (fs *FileStore) ReferenceFor(id, rootKey string) map[string]int64 {
	fs.mu.Lock()
	defer fs.mu.Unlock()
	fs.expireLocked()
	grant := fs.sessions[id]
	if grant == nil || (rootKey != "" && grant.rootKey != rootKey) {
		return nil
	}
	if len(grant.reference) == 0 {
		return nil
	}
	out := make(map[string]int64, len(grant.reference))
	for k, v := range grant.reference {
		out[k] = v
	}
	return out
}

// ReferenceFastaFor returns the canonical reference FASTA path recorded for a live viewer session.
func (fs *FileStore) ReferenceFastaFor(id, rootKey string) string {
	fs.mu.Lock()
	defer fs.mu.Unlock()
	fs.expireLocked()
	grant := fs.sessions[id]
	if grant == nil || (rootKey != "" && grant.rootKey != rootKey) {
		return ""
	}
	return grant.referenceFasta
}

// TrackAuthorizerFor returns the path authorizer recorded for a live viewer session.
func (fs *FileStore) TrackAuthorizerFor(id, rootKey string) PathAuthorizer {
	fs.mu.Lock()
	defer fs.mu.Unlock()
	fs.expireLocked()
	grant := fs.sessions[id]
	if grant == nil || (rootKey != "" && grant.rootKey != rootKey) {
		return nil
	}
	return grant.trackPath
}

// AddTrackFiles grants additional local track files onto an existing live viewer session.
func (fs *FileStore) AddTrackFiles(ctx context.Context, id, rootKey string, trackFiles []string, trackPath PathAuthorizer) (*GrantResult, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	fs.mu.Lock()
	fs.expireLocked()
	grant := fs.sessions[id]
	if grant == nil || (rootKey != "" && grant.rootKey != rootKey) {
		fs.mu.Unlock()
		return nil, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or expired viewer file grant."}
	}
	token := grant.token
	if trackPath == nil {
		trackPath = grant.trackPath
	}
	checkOnlineOnly := grant.checkOnlineOnly
	fs.mu.Unlock()

	if trackPath == nil {
		trackPath = LocalViewerPath
	}
	if checkOnlineOnly == nil {
		checkOnlineOnly = dataless.IsOnlineOnlyPath
	}

	seen := make(map[string]struct{}, len(trackFiles))
	entries := make(map[string]grantedFile, len(trackFiles))
	urls := make(map[string]string, len(trackFiles))
	for _, f := range trackFiles {
		if f == "" {
			continue
		}
		if _, dup := seen[f]; dup {
			continue
		}
		seen[f] = struct{}{}
		vf, err := openLocalViewerFile(ctx, f, trackPath, true, false, checkOnlineOnly)
		if err != nil {
			return nil, mapViewerOpenError(err, f)
		}
		revision, revisionErr := readFileRevision(vf.file, vf.meta)
		_ = vf.Close()
		if revisionErr != nil {
			return nil, mapViewerRevisionError(revisionErr, vf.canonical)
		}

		fileID, rerr := randomBase64URL(24)
		if rerr != nil {
			return nil, rerr
		}
		entries[fileID] = grantedFile{
			revision:  revision,
			path:      f,
			id:        vf.meta.ObjectID(),
			size:      vf.meta.Size,
			mtimeNs:   vf.meta.MtimeNs,
			ctimeNs:   vf.meta.CtimeNs,
			reference: false,
			rootID:    vf.rootID,
			hasRootID: vf.hasRootID,
			trackPath: trackPath,
		}
		urls[f] = "/viewer-data/" + id + "/" + fileID
	}

	fs.mu.Lock()
	defer fs.mu.Unlock()
	fs.expireLocked()
	grant = fs.sessions[id]
	if grant == nil || (rootKey != "" && grant.rootKey != rootKey) {
		return nil, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or expired viewer file grant."}
	}
	for fileID, entry := range entries {
		grant.files[fileID] = entry
	}
	grant.touched = fs.now()

	return &GrantResult{
		ID:      id,
		Headers: map[string]string{strings.ToLower(TokenHeader): token},
		URLs:    urls,
	}, nil
}

// PrecheckRequest validates the viewer session path, viewer token, and HTTP method purely in memory
// so unauthenticated requests never trigger settings file reads on disk.
func (fs *FileStore) PrecheckRequest(r *http.Request, pathname string) *auth.HTTPError {
	m := localDataPathRe.FindStringSubmatch(pathname)
	if m == nil {
		return &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or expired viewer file grant."}
	}
	sessionID, fileID := m[1], m[2]
	supplied := singleHeaderValue(r.Header, TokenHeader)

	fs.mu.Lock()
	fs.expireLocked()
	grant := fs.sessions[sessionID]
	valid := false
	if grant != nil {
		_, fileOK := grant.files[fileID]
		valid = fileOK && auth.ValidAPIToken(supplied, grant.token)
	}
	fs.mu.Unlock()

	if !valid {
		return &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or expired viewer file grant."}
	}
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		return &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Viewer files are read-only."}
	}
	return nil
}

// PrecheckCfastaRequest validates the /viewer-cfasta/{sessionID}/{fileID} path, token, and method purely in memory.
func (fs *FileStore) PrecheckCfastaRequest(r *http.Request, pathname string) *auth.HTTPError {
	m := localCfastaPathRe.FindStringSubmatch(pathname)
	if m == nil {
		return &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or expired viewer file grant."}
	}
	sessionID, fileID := m[1], m[2]
	supplied := singleHeaderValue(r.Header, TokenHeader)

	fs.mu.Lock()
	fs.expireLocked()
	grant := fs.sessions[sessionID]
	valid := false
	if grant != nil {
		_, fileOK := grant.files[fileID]
		valid = fileOK && auth.ValidAPIToken(supplied, grant.token)
	}
	fs.mu.Unlock()

	if !valid {
		return &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or expired viewer file grant."}
	}
	if r.Method != http.MethodGet {
		return &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Viewer cFASTA slices are read-only."}
	}
	return nil
}

// ServeCfastaSlice handles GET /viewer-cfasta/{sessionID}/{fileID}?chr=...&start=...&end=...
// returning a JSON slice of consensus symbols + insertions (or zoomed-out bins).
func (fs *FileStore) ServeCfastaSlice(w http.ResponseWriter, r *http.Request, pathname string, roots []string, rootKey string) *auth.HTTPError {
	m := localCfastaPathRe.FindStringSubmatch(pathname)
	if m == nil {
		return &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or expired viewer file grant."}
	}
	sessionID, fileID := m[1], m[2]
	supplied := singleHeaderValue(r.Header, TokenHeader)

	fs.mu.Lock()
	fs.expireLocked()
	grant := fs.sessions[sessionID]
	var (
		file            grantedFile
		fileOK          bool
		faiGranted      *grantedFile
		gziGranted      *grantedFile
		trackPath       PathAuthorizer
		checkOnlineOnly OnlineOnlyFunc
		tokenOK         bool
		keyOK           bool
	)
	if grant != nil {
		file, fileOK = grant.files[fileID]
		trackPath = grant.trackPath
		checkOnlineOnly = grant.checkOnlineOnly
		tokenOK = auth.ValidAPIToken(supplied, grant.token)
		keyOK = grant.rootKey == rootKey
		if fileOK && tokenOK && keyOK {
			grant.touched = fs.now()
			faiPath := file.path + ".fai"
			gziPath := file.path + ".gzi"
			for _, candidate := range grant.files {
				if candidate.path == faiPath {
					cp := candidate
					faiGranted = &cp
				} else if candidate.path == gziPath {
					cp := candidate
					gziGranted = &cp
				}
			}
		}
	}
	fs.mu.Unlock()

	if grant == nil || !fileOK || !tokenOK || !keyOK {
		return &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or expired viewer file grant."}
	}
	if r.Method != http.MethodGet {
		return &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Viewer cFASTA slices are read-only."}
	}

	q := r.URL.Query()
	chr := strings.TrimSpace(q.Get("chr"))
	startVal, err1 := strconv.ParseInt(q.Get("start"), 10, 64)
	endVal, err2 := strconv.ParseInt(q.Get("end"), 10, 64)
	if chr == "" || err1 != nil || err2 != nil || startVal < 0 || endVal < startVal {
		return &auth.HTTPError{Status: http.StatusBadRequest, Message: "Supply valid chr, start, and end parameters."}
	}

	openVerified := func(gf grantedFile) (*verifiedFile, *auth.HTTPError) {
		authFn := gf.trackPath
		if authFn == nil {
			authFn = trackPath
		}
		vf, err := openLocalViewerFile(r.Context(), gf.path, authFn, true, gf.approvedOnlineOnly, checkOnlineOnly)
		if err != nil {
			return nil, toHTTPError(mapViewerOpenError(err, gf.path))
		}
		meta := vf.meta
		if !meta.IsRegular || !gf.id.Valid() || meta.ObjectID() != gf.id ||
			meta.Size != gf.size || meta.MtimeNs != gf.mtimeNs || meta.CtimeNs != gf.ctimeNs || !gf.matchesRevision(vf) {
			_ = vf.Close()
			return nil, &auth.HTTPError{Status: http.StatusConflict, Message: "Viewer file changed. Open it again."}
		}
		return vf, nil
	}

	dataVF, herr := openVerified(file)
	if herr != nil {
		return herr
	}
	defer dataVF.Close()

	var faiHandle *os.File
	if faiGranted != nil {
		vf, fherr := openVerified(*faiGranted)
		if fherr != nil {
			return fherr
		}
		defer vf.Close()
		faiHandle = vf.file
	}
	var gziHandle *os.File
	if gziGranted != nil {
		vf, gherr := openVerified(*gziGranted)
		if gherr != nil {
			return gherr
		}
		defer vf.Close()
		gziHandle = vf.file
	}

	slice, err := ReadCfastaSlice(dataVF.file, dataVF.meta.Size, faiHandle, gziHandle, filepath.Base(file.path), chr, startVal, endVal)
	if err != nil {
		return &auth.HTTPError{Status: http.StatusBadRequest, Message: err.Error()}
	}
	payload, err := json.Marshal(slice)
	if err != nil {
		return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not encode cFASTA slice."}
	}
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Content-Length", strconv.Itoa(len(payload)))
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(payload)
	return nil
}

// RsidIndexFor returns the active session's verified rsID index if rootKey matches.
func (fs *FileStore) RsidIndexFor(id, rootKey string) *RsidIndex {
	fs.mu.Lock()
	defer fs.mu.Unlock()
	fs.expireLocked()
	grant, ok := fs.sessions[id]
	if !ok || grant.rootKey != rootKey {
		return nil
	}
	grant.touched = fs.now()
	return grant.rsidIndex
}

// Revoke removes a session grant immediately.
func (fs *FileStore) Revoke(id string) {
	fs.mu.Lock()
	defer fs.mu.Unlock()
	fs.deleteLocked(id)
}

func (fs *FileStore) deleteLocked(id string) {
	delete(fs.sessions, id)
	for i, k := range fs.order {
		if k == id {
			fs.order = append(fs.order[:i], fs.order[i+1:]...)
			break
		}
	}
}

func (fs *FileStore) expireLocked() {
	now := fs.now()
	kept := fs.order[:0]
	for _, id := range fs.order {
		grant, ok := fs.sessions[id]
		if !ok {
			continue
		}
		if now.Sub(grant.touched) > DefaultIdleLifetime {
			delete(fs.sessions, id)
			continue
		}
		kept = append(kept, id)
	}
	fs.order = kept
}

// Serve handles GET/HEAD /viewer-data/{sessionID}/{fileID} with no-follow confinement,
// inode/mtime pinning, and backpressured byte-range streaming.
func (fs *FileStore) Serve(w http.ResponseWriter, r *http.Request, pathname string, roots []string, rootKey string) *auth.HTTPError {
	m := localDataPathRe.FindStringSubmatch(pathname)
	if m == nil {
		return &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or expired viewer file grant."}
	}
	sessionID, fileID := m[1], m[2]
	supplied := singleHeaderValue(r.Header, TokenHeader)

	fs.mu.Lock()
	fs.expireLocked()
	grant := fs.sessions[sessionID]
	var (
		file            grantedFile
		fileOK          bool
		trackPath       PathAuthorizer
		checkOnlineOnly OnlineOnlyFunc
		tokenOK         bool
		keyOK           bool
	)
	if grant != nil {
		file, fileOK = grant.files[fileID]
		trackPath = grant.trackPath
		checkOnlineOnly = grant.checkOnlineOnly
		tokenOK = auth.ValidAPIToken(supplied, grant.token)
		keyOK = grant.rootKey == rootKey
		if fileOK && tokenOK && keyOK {
			grant.touched = fs.now()
		}
	}
	fs.mu.Unlock()

	if grant == nil || !fileOK || !tokenOK || !keyOK {
		return &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or expired viewer file grant."}
	}
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		return &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Viewer files are read-only."}
	}

	var (
		vf  *verifiedFile
		err error
	)
	if file.reference {
		var expectedRoot *dirIdentity
		if file.hasRootID {
			idCopy := file.rootID
			expectedRoot = &idCopy
		}
		vf, err = openGuardedViewerFile(r.Context(), file.path, roots, true, file.approvedOnlineOnly, checkOnlineOnly, expectedRoot)
	} else {
		authFn := file.trackPath
		if authFn == nil {
			authFn = trackPath
		}
		vf, err = openLocalViewerFile(r.Context(), file.path, authFn, true, file.approvedOnlineOnly, checkOnlineOnly)
	}
	if err != nil {
		return toHTTPError(mapViewerOpenError(err, file.path))
	}
	defer vf.Close()

	handle := vf.file
	meta := vf.meta
	if !meta.IsRegular || !file.id.Valid() || meta.ObjectID() != file.id ||
		meta.Size != file.size || meta.MtimeNs != file.mtimeNs || meta.CtimeNs != file.ctimeNs || !file.matchesRevision(vf) {
		return &auth.HTTPError{Status: http.StatusConflict, Message: "Viewer file changed. Open it again."}
	}

	w.Header().Set("Accept-Ranges", "bytes")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", "application/octet-stream")

	rangeHeader, rangeSingle := singleRangeHeaderValue(r.Header)
	bodyless := r.Method == http.MethodHead
	var (
		br ByteRange
		ok bool
	)
	if rangeSingle {
		br, ok = ParseByteRange(rangeHeader, meta.Size, bodyless, DefaultMaxImplicitReadBytes)
	}
	if !ok {
		w.Header().Set("Content-Range", fmt.Sprintf("bytes */%d", meta.Size))
		w.Header().Set("Content-Length", "0")
		w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
		return nil
	}

	var length int64
	if meta.Size > 0 {
		length = br.End - br.Start + 1
	}
	w.Header().Set("Content-Length", strconv.FormatInt(length, 10))
	if br.Partial {
		w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", br.Start, br.End, meta.Size))
		w.WriteHeader(http.StatusPartialContent)
	} else {
		w.WriteHeader(http.StatusOK)
	}
	if bodyless || length == 0 {
		return nil
	}

	if _, err := handle.Seek(br.Start, io.SeekStart); err != nil {
		panic(http.ErrAbortHandler)
	}

	buf := make([]byte, StreamChunkBytes)
	remaining := length
	var totalRead int64
	defer func() {
		if fs.onRead != nil {
			fs.onRead(ByteRead{FileID: fileID, Start: br.Start, Bytes: totalRead})
		}
	}()
	for remaining > 0 {
		if r.Context().Err() != nil {
			return nil
		}
		chunkLen := int64(len(buf))
		if remaining < chunkLen {
			chunkLen = remaining
		}
		var (
			n       int
			rerr    error
			changed bool
			online  bool
		)
		readWork := func() error {
			n, rerr = handle.Read(buf[:chunkLen])
			if n > 0 {
				curMeta, merr := confined.FileHandleMeta(handle)
				if merr != nil || !curMeta.IsRegular ||
					curMeta.ObjectID() != file.id ||
					curMeta.Size != file.size || curMeta.MtimeNs != file.mtimeNs ||
					curMeta.CtimeNs != file.ctimeNs {
					changed = true
				} else if !file.approvedOnlineOnly && curMeta.IsOnlineOnly {
					online = true
				}
			}
			return nil
		}
		var policyErr error
		if file.approvedOnlineOnly {
			policyErr = dataless.WithMaterialization(readWork)
		} else {
			policyErr = dataless.WithoutRecall(readWork)
		}
		if policyErr != nil || changed || online {
			panic(http.ErrAbortHandler)
		}
		if n > 0 {
			totalRead += int64(n)
			remaining -= int64(n)
			if _, werr := w.Write(buf[:n]); werr != nil {
				return nil
			}
		}
		if rerr != nil {
			if errors.Is(rerr, io.EOF) && remaining == 0 {
				break
			}
			panic(http.ErrAbortHandler)
		}
	}
	return nil
}

func singleHeaderValue(h http.Header, key string) string {
	vals := h.Values(key)
	if len(vals) != 1 {
		return ""
	}
	return vals[0]
}

func singleRangeHeaderValue(h http.Header) (string, bool) {
	vals := h.Values("Range")
	if len(vals) == 0 {
		return "", true
	}
	if len(vals) > 1 {
		return "", false
	}
	return vals[0], true
}

func toHTTPError(err error) *auth.HTTPError {
	var herr *auth.HTTPError
	if errors.As(err, &herr) && herr != nil {
		return herr
	}
	var mp *MissingPathError
	if errors.As(err, &mp) && mp != nil {
		return mp.AsHTTPError()
	}
	if IsMissingViewerPath(err) {
		return &auth.HTTPError{Status: http.StatusNotFound, Message: "Viewer file not found."}
	}
	return &auth.HTTPError{Status: http.StatusInternalServerError, Message: err.Error()}
}
