package viewer

import (
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	toml "github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	upstreamRangeBytes  int64 = 64 << 20 // 64 MiB CLI /v1/viewer-file GET cap
	maxRemoteConfigSize int64 = 16 << 10 // 16 KiB TOML config cap
	maxRemoteImports          = 8
	maxRemoteRevoked          = 128
	remoteHeadTimeout         = 30 * time.Second
	remoteServeTimeout        = 120 * time.Second
)

var (
	remoteDataPathRe    = regexp.MustCompile(`^/viewer-remote-data/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)$`)
	remoteOwnerRe       = regexp.MustCompile(`^[A-Za-z0-9_-]{1,128}$`)
	remoteHeadRangeRe   = regexp.MustCompile(`^(?:bytes 0-0/|bytes \*/)(\d+)$`)
	remoteWinAbsPrefix  = regexp.MustCompile(`^[A-Za-z]:[\\/]`)
	remoteUNCPrefix     = regexp.MustCompile(`^[/\\]{2}|^\\\\[?.]`)
	errRedirectsBlocked = errors.New("redirects are disabled for remote viewer requests")
)

func isValidRemoteToken(s string) bool {
	if len(s) < 32 || len(s) > 4096 {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-') {
			return false
		}
	}
	return true
}

type remoteConfigTOML struct {
	URL   string `toml:"url"`
	Token string `toml:"token"`
}

type remoteAddress struct {
	ID    string
	URL   string
	Token string
}

// RemoteConnection manages the operator-imported remote viewer credentials outside served bundle files.
type RemoteConnection struct {
	configFile string

	// opMu serializes disk load/import/forget operations (matching Node's promise queue).
	opMu sync.Mutex
	// stateMu guards in-memory generation, active import registrations, and loaded connection.
	stateMu          sync.Mutex
	connection       *remoteAddress
	loaded           bool
	generation       uint64
	imports          map[string]uint64
	beforeRenameHook func()
	afterReadHook    func()
}

// NewRemoteConnection creates a RemoteConnection backed by configFile.
func NewRemoteConnection(configFile string) *RemoteConnection {
	return &RemoteConnection{
		configFile: configFile,
		imports:    make(map[string]uint64),
	}
}

// Status loads the saved connection (if not yet loaded) and returns its public status without token.
func (rc *RemoteConnection) Status() (RemoteStatus, *auth.HTTPError) {
	rc.opMu.Lock()
	defer rc.opMu.Unlock()

	rc.stateMu.Lock()
	loaded := rc.loaded
	cur := rc.connection
	rc.stateMu.Unlock()

	if !loaded {
		addr, err := readRemoteConnectionFile(rc.configFile)
		if err != nil && !IsMissingViewerPath(err) {
			return RemoteStatus{}, &auth.HTTPError{Status: http.StatusBadRequest, Message: "remoteConfigurationInvalid"}
		}
		if rc.afterReadHook != nil {
			rc.afterReadHook()
		}
		id := newUUIDv4()
		rc.stateMu.Lock()
		// Only Forget can settle the connection during this read: opMu holds back Import. An import
		// that has merely begun may still be cancelled, so it must not discard the saved server.
		if !rc.loaded {
			if err == nil {
				rc.connection = &remoteAddress{ID: id, URL: addr.URL, Token: addr.Token}
			}
			rc.loaded = true
		}
		cur = rc.connection
		rc.stateMu.Unlock()
	}

	if cur == nil {
		return RemoteStatus{}, nil
	}
	return RemoteStatus{ID: cur.ID, Destination: cur.URL}, nil
}

// BeginImport registers a pending credential import for owner and returns its generation token.
func (rc *RemoteConnection) BeginImport(owner string) (uint64, *auth.HTTPError) {
	rc.stateMu.Lock()
	defer rc.stateMu.Unlock()
	if !remoteOwnerRe.MatchString(owner) || len(rc.imports) >= maxRemoteImports {
		return 0, &auth.HTTPError{Status: http.StatusBadRequest, Message: "remoteConfigurationInvalid"}
	}
	if _, exists := rc.imports[owner]; exists {
		return 0, &auth.HTTPError{Status: http.StatusBadRequest, Message: "remoteConfigurationInvalid"}
	}
	rc.generation++
	gen := rc.generation
	rc.imports[owner] = gen
	return gen, nil
}

// FinishImport clears the pending import registration for owner.
func (rc *RemoteConnection) FinishImport(owner string) {
	rc.stateMu.Lock()
	delete(rc.imports, owner)
	rc.stateMu.Unlock()
}

// CancelImport invalidates owner's import if it is still the latest generation.
func (rc *RemoteConnection) CancelImport(owner string) {
	rc.stateMu.Lock()
	if gen, ok := rc.imports[owner]; ok && gen == rc.generation {
		rc.generation++
	}
	delete(rc.imports, owner)
	rc.stateMu.Unlock()
}

// CancelImports invalidates all pending imports.
func (rc *RemoteConnection) CancelImports() {
	rc.stateMu.Lock()
	for owner, gen := range rc.imports {
		if gen == rc.generation {
			rc.generation++
		}
		delete(rc.imports, owner)
	}
	rc.stateMu.Unlock()
}

// Import validates and atomically persists a remote viewer config.toml if generation is still current.
func (rc *RemoteConnection) Import(file string, generation uint64) (RemoteStatus, *auth.HTTPError) {
	rc.opMu.Lock()
	defer rc.opMu.Unlock()

	if !rc.isGenerationCurrent(generation) {
		return RemoteStatus{}, &auth.HTTPError{Status: http.StatusConflict, Message: "remoteConnectionChanged"}
	}
	addr, err := readRemoteConnectionFile(file)
	if err != nil {
		return RemoteStatus{}, &auth.HTTPError{Status: http.StatusBadRequest, Message: "remoteConfigurationInvalid"}
	}
	return rc.persistImportedAddressLocked(addr, generation)
}

// ImportFromRoot reads relSlash relative to a verified browse root directory without following
// any symlinks or reparse points along rootDir or relSlash, then validates and persists the
// remote viewer configuration if generation is still current.
func (rc *RemoteConnection) ImportFromRoot(rootDir, relSlash string, generation uint64) (RemoteStatus, *auth.HTTPError) {
	rc.opMu.Lock()
	defer rc.opMu.Unlock()

	if !rc.isGenerationCurrent(generation) {
		return RemoteStatus{}, &auth.HTTPError{Status: http.StatusConflict, Message: "remoteConnectionChanged"}
	}
	addr, herr := readRemoteConnectionFileInRoot(rootDir, relSlash)
	if herr != nil {
		return RemoteStatus{}, herr
	}
	return rc.persistImportedAddressLocked(addr, generation)
}

func (rc *RemoteConnection) persistImportedAddressLocked(addr remoteConfigTOML, generation uint64) (RemoteStatus, *auth.HTTPError) {
	if !rc.isGenerationCurrent(generation) {
		return RemoteStatus{}, &auth.HTTPError{Status: http.StatusConflict, Message: "remoteConnectionChanged"}
	}

	dir := filepath.Dir(rc.configFile)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return RemoteStatus{}, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "remoteConfigurationInvalid"}
	}
	if runtime.GOOS != "windows" {
		_ = os.Chmod(dir, 0o700)
	}
	encoded, err := toml.Marshal(addr)
	if err != nil {
		return RemoteStatus{}, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "remoteConfigurationInvalid"}
	}

	tmpPath := rc.configFile + "." + newUUIDv4()
	defer func() {
		_ = os.Remove(tmpPath)
	}()
	f, err := os.OpenFile(tmpPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if err != nil {
		return RemoteStatus{}, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "remoteConfigurationInvalid"}
	}
	_, werr := f.Write(encoded)
	cerr := f.Close()
	if werr != nil || cerr != nil {
		return RemoteStatus{}, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "remoteConfigurationInvalid"}
	}
	if runtime.GOOS != "windows" {
		_ = os.Chmod(tmpPath, 0o600)
	}
	if rc.beforeRenameHook != nil {
		rc.beforeRenameHook()
	}

	id := newUUIDv4()
	rc.stateMu.Lock()
	if rc.generation != generation {
		rc.stateMu.Unlock()
		return RemoteStatus{}, &auth.HTTPError{Status: http.StatusConflict, Message: "remoteConnectionChanged"}
	}
	if err := os.Rename(tmpPath, rc.configFile); err != nil {
		rc.stateMu.Unlock()
		return RemoteStatus{}, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "remoteConfigurationInvalid"}
	}
	rc.connection = &remoteAddress{ID: id, URL: addr.URL, Token: addr.Token}
	rc.loaded = true
	rc.stateMu.Unlock()
	return RemoteStatus{ID: id, Destination: addr.URL}, nil
}

// Forget immediately invalidates the active connection in memory and removes the persisted
// config file. Returns an error if removing the file fails for any reason other than ENOENT.
func (rc *RemoteConnection) Forget() *auth.HTTPError {
	rc.stateMu.Lock()
	rc.generation++
	clear(rc.imports)
	rc.connection = nil
	rc.loaded = true
	rc.stateMu.Unlock()

	rc.opMu.Lock()
	defer rc.opMu.Unlock()
	// A replacement may have committed while Forget waited for the disk lock.
	// A pending or cancelled import alone must not preserve the old file.
	rc.stateMu.Lock()
	replaced := rc.connection != nil
	rc.stateMu.Unlock()
	if replaced {
		return nil
	}
	err := os.Remove(rc.configFile)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not remove remote viewer configuration."}
	}
	return nil
}

// Require verifies that id matches the active connection and returns its URL and bearer token.
func (rc *RemoteConnection) Require(id string) (*remoteAddress, *auth.HTTPError) {
	if _, herr := rc.Status(); herr != nil {
		return nil, herr
	}
	rc.stateMu.Lock()
	cur := rc.connection
	rc.stateMu.Unlock()
	if cur == nil || cur.ID != id {
		return nil, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "remoteConnectionChanged"}
	}
	cp := *cur
	return &cp, nil
}

func (rc *RemoteConnection) isGenerationCurrent(gen uint64) bool {
	rc.stateMu.Lock()
	defer rc.stateMu.Unlock()
	return rc.generation == gen
}

func readRemoteConnectionFileInRoot(rootDir, relSlash string) (remoteConfigTOML, *auth.HTTPError) {
	var raw []byte
	var openErr error
	scopeErr := dataless.WithoutRecall(func() error {
		preMeta, serr := confined.StatInDirNoFollow(rootDir, relSlash)
		if serr != nil {
			openErr = serr
			return nil
		}
		if preMeta.IsSymlink {
			openErr = confined.ErrSymlink
			return nil
		}
		if !preMeta.IsRegular {
			openErr = confined.ErrNotRegular
			return nil
		}
		if preMeta.IsOnlineOnly {
			openErr = confined.ErrOnlineOnly
			return nil
		}
		if preMeta.Size > maxRemoteConfigSize {
			openErr = confined.ErrTooLarge
			return nil
		}
		f, meta, oerr := confined.OpenRegularInDirNoFollow(rootDir, relSlash, false)
		if oerr != nil {
			openErr = oerr
			return nil
		}
		defer f.Close()
		if !meta.IsRegular {
			openErr = confined.ErrNotRegular
			return nil
		}
		if meta.IsOnlineOnly {
			openErr = confined.ErrOnlineOnly
			return nil
		}
		if meta.Size > maxRemoteConfigSize {
			openErr = confined.ErrTooLarge
			return nil
		}
		buf, rerr := io.ReadAll(io.LimitReader(f, maxRemoteConfigSize+1))
		if rerr != nil {
			openErr = rerr
			return nil
		}
		if int64(len(buf)) > maxRemoteConfigSize {
			openErr = confined.ErrTooLarge
			return nil
		}
		raw = buf
		return nil
	})
	if scopeErr != nil {
		return remoteConfigTOML{}, &auth.HTTPError{Status: http.StatusForbidden, Message: "This selection is not available in the allowed folders."}
	}
	if openErr != nil {
		switch {
		case errors.Is(openErr, confined.ErrSymlink), errors.Is(openErr, confined.ErrOutsideRoot),
			errors.Is(openErr, confined.ErrNotRegular), errors.Is(openErr, confined.ErrOnlineOnly),
			IsMissingViewerPath(openErr):
			return remoteConfigTOML{}, &auth.HTTPError{Status: http.StatusForbidden, Message: "This selection is not available in the allowed folders."}
		default:
			return remoteConfigTOML{}, &auth.HTTPError{Status: http.StatusBadRequest, Message: "remoteConfigurationInvalid"}
		}
	}
	parsed, err := parseRemoteConnectionTOML(raw)
	if err != nil {
		return remoteConfigTOML{}, &auth.HTTPError{Status: http.StatusBadRequest, Message: "remoteConfigurationInvalid"}
	}
	return parsed, nil
}

func readRemoteConnectionFile(file string) (remoteConfigTOML, error) {
	var raw []byte
	err := dataless.WithoutRecall(func() error {
		abs, aerr := filepath.Abs(file)
		if aerr != nil {
			return aerr
		}
		parentDir := filepath.Dir(abs)
		base := filepath.Base(abs)
		canonParent, perr := filepath.EvalSymlinks(parentDir)
		if perr != nil {
			return perr
		}
		dirFD, derr := confined.OpenDirNoFollow(canonParent)
		if derr != nil {
			return derr
		}
		defer dirFD.Close()
		preMeta, serr := confined.StatChildNoFollow(dirFD, base)
		if serr != nil {
			return serr
		}
		if preMeta.IsSymlink || !preMeta.IsRegular || preMeta.IsOnlineOnly || preMeta.Size > maxRemoteConfigSize {
			return errors.New("remoteConfigurationInvalid")
		}
		f, oerr := confined.OpenChildFileNoFollow(dirFD, base, false)
		if oerr != nil {
			return oerr
		}
		defer f.Close()
		meta, merr := confined.FileHandleMeta(f)
		if merr != nil {
			return merr
		}
		if !meta.IsRegular || meta.IsOnlineOnly || meta.Size > maxRemoteConfigSize {
			return errors.New("remoteConfigurationInvalid")
		}
		buf, rerr := io.ReadAll(io.LimitReader(f, maxRemoteConfigSize+1))
		if rerr != nil {
			return rerr
		}
		if int64(len(buf)) > maxRemoteConfigSize {
			return errors.New("remoteConfigurationInvalid")
		}
		raw = buf
		return nil
	})
	if err != nil {
		return remoteConfigTOML{}, err
	}
	return parseRemoteConnectionTOML(raw)
}

func parseRemoteConnectionTOML(raw []byte) (remoteConfigTOML, error) {
	var parsed remoteConfigTOML
	if err := toml.Unmarshal(raw, &parsed); err != nil {
		return remoteConfigTOML{}, errors.New("remoteConfigurationInvalid")
	}
	if parsed.URL == "" || !isValidRemoteToken(parsed.Token) {
		return remoteConfigTOML{}, errors.New("remoteConfigurationInvalid")
	}
	u, err := url.Parse(parsed.URL)
	if err != nil {
		return remoteConfigTOML{}, errors.New("remoteConfigurationInvalid")
	}
	scheme := strings.ToLower(u.Scheme)
	if (scheme != "https" && scheme != "http") || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.ForceQuery || u.Fragment != "" {
		return remoteConfigTOML{}, errors.New("remoteConfigurationInvalid")
	}
	switch u.Path {
	case "", "/", "/v1", "/v1/":
	default:
		return remoteConfigTOML{}, errors.New("remoteConfigurationInvalid")
	}
	return remoteConfigTOML{
		URL:   scheme + "://" + u.Host + "/v1",
		Token: parsed.Token,
	}, nil
}

type remoteGrantedFile struct {
	path      string
	size      int64
	versioned bool
}

type remoteGrant struct {
	id           string
	owner        string
	connectionID string
	token        string
	touched      time.Time
	files        map[string]remoteGrantedFile
	ctx          context.Context
	cancel       context.CancelFunc
}

type pendingRemoteOpen struct {
	cancel      context.CancelFunc
	invalidated bool
}

// RemoteViewer proxies loopback-only, revocable byte-range capabilities to one operator-selected CLI server.
type RemoteViewer struct {
	Connection *RemoteConnection

	client                *http.Client
	transport             *http.Transport
	now                   func() time.Time
	beforePublishHook     func()
	beforeBeginImportHook func()

	mu           sync.Mutex
	grantOrder   []string
	grants       map[string]*remoteGrant
	pending      map[string]*pendingRemoteOpen
	revokedOrder []string
	revoked      map[string]struct{}
}

// NewRemoteViewer creates a RemoteViewer with a clean non-redirecting HTTP transport.
func NewRemoteViewer(connection *RemoteConnection) *RemoteViewer {
	transport := &http.Transport{
		Proxy: nil, // Never inherit HTTP_PROXY for operator-configured remote viewer servers.
		DialContext: (&net.Dialer{
			Timeout:   10 * time.Second,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		MaxIdleConns:          32,
		MaxIdleConnsPerHost:   8,
		IdleConnTimeout:       90 * time.Second,
		ResponseHeaderTimeout: 30 * time.Second,
	}
	client := &http.Client{
		Transport: transport,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return errRedirectsBlocked
		},
	}
	return &RemoteViewer{
		Connection: connection,
		client:     client,
		transport:  transport,
		now:        time.Now,
		grants:     make(map[string]*remoteGrant),
		pending:    make(map[string]*pendingRemoteOpen),
		revoked:    make(map[string]struct{}),
	}
}

// Close revokes all active remote viewer sessions and closes idle connections.
func (rv *RemoteViewer) Close() {
	if rv == nil {
		return
	}
	rv.RevokeAll()
	if rv.transport != nil {
		rv.transport.CloseIdleConnections()
	}
}

// Revoke cancels any pending import/open and revokes grants matching session ID or owner requestID.
func (rv *RemoteViewer) Revoke(id string) {
	rv.mu.Lock()
	// Lock order: rv.mu -> rv.Connection.stateMu (RemoteConnection never calls back into RemoteViewer).
	rv.Connection.CancelImport(id)
	var cancels []context.CancelFunc
	if _, already := rv.revoked[id]; !already {
		rv.revoked[id] = struct{}{}
		rv.revokedOrder = append(rv.revokedOrder, id)
		for len(rv.revokedOrder) > maxRemoteRevoked {
			oldest := rv.revokedOrder[0]
			rv.revokedOrder = rv.revokedOrder[1:]
			delete(rv.revoked, oldest)
		}
	}
	if p, ok := rv.pending[id]; ok {
		p.invalidated = true
		cancels = append(cancels, p.cancel)
	}
	kept := rv.grantOrder[:0]
	for _, gid := range rv.grantOrder {
		g, ok := rv.grants[gid]
		if !ok {
			continue
		}
		if gid == id || g.owner == id {
			cancels = append(cancels, g.cancel)
			delete(rv.grants, gid)
			continue
		}
		kept = append(kept, gid)
	}
	rv.grantOrder = kept
	rv.mu.Unlock()

	for _, c := range cancels {
		c()
	}
}

func (rv *RemoteViewer) revokeAllLocked() []context.CancelFunc {
	rv.Connection.CancelImports()
	var cancels []context.CancelFunc
	for _, p := range rv.pending {
		p.invalidated = true
		cancels = append(cancels, p.cancel)
	}
	for _, gid := range rv.grantOrder {
		if g, ok := rv.grants[gid]; ok {
			cancels = append(cancels, g.cancel)
			delete(rv.grants, gid)
		}
	}
	rv.grantOrder = rv.grantOrder[:0]
	return cancels
}

// RevokeAll cancels all imports, pending opens, and active remote viewer grants.
func (rv *RemoteViewer) RevokeAll() {
	rv.mu.Lock()
	cancels := rv.revokeAllLocked()
	rv.mu.Unlock()

	for _, c := range cancels {
		c()
	}
}

// BeginImport revokes existing grants and starts an operator credential import for owner.
func (rv *RemoteViewer) BeginImport(owner string) (uint64, *auth.HTTPError) {
	rv.mu.Lock()
	if _, isRevoked := rv.revoked[owner]; isRevoked {
		rv.mu.Unlock()
		return 0, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "remoteGrantExpired"}
	}
	cancels := rv.revokeAllLocked()
	if rv.beforeBeginImportHook != nil {
		rv.beforeBeginImportHook()
	}
	gen, herr := rv.Connection.BeginImport(owner)
	rv.mu.Unlock()

	for _, c := range cancels {
		c()
	}
	return gen, herr
}

// Open validates consent, remote paths, and upstream file sizes via HEAD preflight,
// then issues a revocable loopback-only capability grant.
func (rv *RemoteViewer) Open(
	ctx context.Context,
	owner, connectionID, input, index, fasta, locus string,
	confirmed bool,
) (*Session, *auth.HTTPError) {
	if !confirmed {
		return nil, &auth.HTTPError{Status: http.StatusForbidden, Message: "remoteConsentRequired"}
	}
	rv.mu.Lock()
	_, isRevoked := rv.revoked[owner]
	_, isPending := rv.pending[owner]
	if isRevoked {
		rv.mu.Unlock()
		return nil, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "remoteGrantExpired"}
	}
	if !remoteOwnerRe.MatchString(owner) || isPending {
		rv.mu.Unlock()
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "remoteUnavailable"}
	}
	openCtx, openCancel := context.WithCancel(ctx)
	pendingEntry := &pendingRemoteOpen{cancel: openCancel}
	rv.pending[owner] = pendingEntry
	rv.mu.Unlock()

	defer func() {
		openCancel()
		rv.mu.Lock()
		if rv.pending[owner] == pendingEntry {
			delete(rv.pending, owner)
		}
		rv.mu.Unlock()
	}()

	return rv.createSession(openCtx, pendingEntry, owner, connectionID, input, index, fasta, locus)
}

func (rv *RemoteViewer) createSession(
	ctx context.Context,
	pendingEntry *pendingRemoteOpen,
	owner, connectionID, input, index, fasta, locus string,
) (*Session, *auth.HTTPError) {
	position, err := LocalViewerLocus(locus)
	if err != nil {
		var fe *FileError
		if errors.As(err, &fe) {
			return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: fe.Code}
		}
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "invalidLocus"}
	}

	address, herr := rv.Connection.Require(connectionID)
	if herr != nil {
		return nil, herr
	}

	name := path.Base(strings.ReplaceAll(input, "\\", "/"))
	lowerName := strings.ToLower(name)
	var format string
	switch {
	case strings.HasSuffix(lowerName, ".bam"):
		format = "bam"
	case strings.HasSuffix(lowerName, ".cram"):
		format = "cram"
	case vcfBgzipRe.MatchString(lowerName):
		format = "vcf"
	default:
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "unsupportedFile"}
	}

	referenceName := path.Base(strings.ReplaceAll(fasta, "\\", "/"))
	if !fastaFileRe.MatchString(referenceName) {
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "referenceMissing"}
	}

	rawPaths := []string{input, index, fasta, fasta + ".fai"}
	hasGZI := strings.HasSuffix(strings.ToLower(fasta), ".gz")
	if hasGZI {
		rawPaths = append(rawPaths, fasta+".gzi")
	}
	seenPaths := make(map[string]struct{}, len(rawPaths))
	paths := make([]string, 0, len(rawPaths))
	for _, p := range rawPaths {
		if err := validateRemotePath(p); err != nil {
			return nil, err
		}
		if _, dup := seenPaths[p]; dup {
			continue
		}
		seenPaths[p] = struct{}{}
		paths = append(paths, p)
	}

	sessionID, err := randomBase64URL(24)
	if err != nil {
		return nil, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "remoteUnavailable"}
	}
	token, err := randomBase64URL(32)
	if err != nil {
		return nil, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "remoteUnavailable"}
	}

	entries := make(map[string]remoteGrantedFile, len(paths))
	urls := make(map[string]string, len(paths))
	for _, file := range paths {
		if ctx.Err() != nil {
			return nil, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "remoteGrantExpired"}
		}
		if _, herr := rv.Connection.Require(connectionID); herr != nil {
			return nil, herr
		}
		headCtx, headCancel := context.WithTimeout(ctx, remoteHeadTimeout)
		req, rerr := http.NewRequestWithContext(headCtx, http.MethodHead, buildRemoteFileURL(address.URL, file), nil)
		if rerr != nil {
			headCancel()
			return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "remoteUnavailable"}
		}
		req.Header.Set("Authorization", "Bearer "+address.Token)
		req.Header.Set("Range", "bytes=0-0")

		resp, derr := rv.client.Do(req)
		headCancel()
		if derr != nil {
			if ctx.Err() != nil {
				return nil, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "remoteGrantExpired"}
			}
			return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "remoteUnavailable"}
		}
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4<<10))
		_ = resp.Body.Close()

		m := remoteHeadRangeRe.FindStringSubmatch(resp.Header.Get("Content-Range"))
		var size int64 = -1
		if m != nil {
			if parsed, perr := strconv.ParseInt(m[1], 10, 64); perr == nil && parsed <= MaxSafeJSInteger {
				size = parsed
			}
		}
		validStatus := resp.StatusCode == http.StatusPartialContent ||
			(resp.StatusCode == http.StatusRequestedRangeNotSatisfiable && size == 0)
		if !validStatus || m == nil || size < 0 {
			status := http.StatusBadGateway
			if resp.StatusCode == http.StatusNotFound {
				status = http.StatusNotFound
			}
			return nil, &auth.HTTPError{Status: status, Message: "remoteUnavailable"}
		}

		fileID, rerr := randomBase64URL(24)
		if rerr != nil {
			return nil, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "remoteUnavailable"}
		}
		entries[fileID] = remoteGrantedFile{
			path:      file,
			size:      size,
			versioned: resp.Header.Get("ETag") != "",
		}
		urls[file] = "/viewer-remote-data/" + sessionID + "/" + fileID
	}

	if _, herr := rv.Connection.Require(connectionID); herr != nil {
		return nil, herr
	}
	if ctx.Err() != nil {
		return nil, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "remoteGrantExpired"}
	}
	if rv.beforePublishHook != nil {
		rv.beforePublishHook()
	}

	grantCtx, grantCancel := context.WithCancel(context.Background())
	rv.mu.Lock()
	_, isRevoked := rv.revoked[owner]
	if isRevoked || pendingEntry == nil || pendingEntry.invalidated || rv.pending[owner] != pendingEntry || ctx.Err() != nil {
		rv.mu.Unlock()
		grantCancel()
		return nil, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "remoteGrantExpired"}
	}
	var expiredCancels []context.CancelFunc
	rv.expireLocked(&expiredCancels)
	for len(rv.grants) >= MaxSessions && len(rv.grantOrder) > 0 {
		oldest := rv.grantOrder[0]
		rv.grantOrder = rv.grantOrder[1:]
		if g, ok := rv.grants[oldest]; ok {
			expiredCancels = append(expiredCancels, g.cancel)
			delete(rv.grants, oldest)
		}
	}
	rv.grants[sessionID] = &remoteGrant{
		id:           sessionID,
		owner:        owner,
		connectionID: connectionID,
		token:        token,
		touched:      rv.now(),
		files:        entries,
		ctx:          grantCtx,
		cancel:       grantCancel,
	}
	rv.grantOrder = append(rv.grantOrder, sessionID)
	rv.mu.Unlock()
	for _, c := range expiredCancels {
		c()
	}

	headers := map[string]string{strings.ToLower(TokenHeader): token}
	trackType := "alignment"
	if format == "vcf" {
		trackType = "variant"
	}
	ref := Reference{
		ID:              "remote",
		Name:            referenceName,
		FastaURL:        urls[fasta],
		IndexURL:        urls[fasta+".fai"],
		Headers:         headers,
		WholeGenomeView: false,
	}
	if hasGZI {
		ref.CompressedIndexURL = urls[fasta+".gzi"]
	}
	return &Session{
		ID:    sessionID,
		Locus: position,
		Files: Files{
			Reference: ref,
			Tracks: []Track{{
				Name:     EscapeTrackName(name),
				Format:   format,
				Type:     trackType,
				Indexed:  true,
				URL:      urls[input],
				IndexURL: urls[index],
				Headers:  headers,
			}},
		},
	}, nil
}

// Serve handles GET/HEAD /viewer-remote-data/{sessionID}/{fileID} by proxying bounded
// upstream byte ranges with version (ETag) verification and no cookie/redirect leakage.
func (rv *RemoteViewer) Serve(w http.ResponseWriter, r *http.Request, pathname string) *auth.HTTPError {
	m := remoteDataPathRe.FindStringSubmatch(pathname)
	if m == nil {
		return &auth.HTTPError{Status: http.StatusUnauthorized, Message: "remoteGrantExpired"}
	}
	sessionID, fileID := m[1], m[2]
	supplied := singleHeaderValue(r.Header, TokenHeader)

	rv.mu.Lock()
	var expiredCancels []context.CancelFunc
	rv.expireLocked(&expiredCancels)
	grant := rv.grants[sessionID]
	var (
		file         remoteGrantedFile
		fileOK       bool
		tokenOK      bool
		connectionID string
		grantCtx     context.Context
	)
	if grant != nil {
		file, fileOK = grant.files[fileID]
		tokenOK = auth.ValidAPIToken(supplied, grant.token)
		connectionID = grant.connectionID
		grantCtx = grant.ctx
	}
	rv.mu.Unlock()
	for _, c := range expiredCancels {
		c()
	}

	if grant == nil || !fileOK || !tokenOK {
		return &auth.HTTPError{Status: http.StatusUnauthorized, Message: "remoteGrantExpired"}
	}
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		return &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "remoteReadOnly"}
	}

	address, herr := rv.Connection.Require(connectionID)
	if herr != nil {
		return herr
	}

	rangeHeader, rangeSingle := singleRangeHeaderValue(r.Header)
	bodyless := r.Method == http.MethodHead
	var (
		br ByteRange
		ok bool
	)
	if rangeSingle {
		br, ok = ParseByteRange(rangeHeader, file.size, bodyless, DefaultMaxImplicitReadBytes)
	}
	if !ok {
		w.Header().Set("Content-Range", fmt.Sprintf("bytes */%d", file.size))
		w.Header().Set("Content-Length", "0")
		w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
		return nil
	}

	var length int64
	if file.size > 0 {
		length = br.End - br.Start + 1
	}

	reqCtx, cancel := context.WithTimeout(r.Context(), remoteServeTimeout)
	defer cancel()
	stopGrantWatch := context.AfterFunc(grantCtx, cancel)
	defer stopGrantWatch()

	fetchPart := func(first, last int64) (*http.Response, *auth.HTTPError) {
		var partBytes int64
		if file.size > 0 && last >= first {
			partBytes = last - first + 1
		}
		upReq, err := http.NewRequestWithContext(reqCtx, r.Method, buildRemoteFileURL(address.URL, file.path), nil)
		if err != nil {
			return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "remoteUnavailable"}
		}
		upReq.Header.Set("Authorization", "Bearer "+address.Token)
		if partBytes > 0 {
			upReq.Header.Set("Range", fmt.Sprintf("bytes=%d-%d", first, last))
		}
		resp, err := rv.client.Do(upReq)
		if err != nil {
			return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "remoteUnavailable"}
		}
		if (resp.StatusCode < 200 || resp.StatusCode >= 300) && resp.StatusCode != http.StatusRequestedRangeNotSatisfiable {
			_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4<<10))
			_ = resp.Body.Close()
			return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "remoteUnavailable"}
		}
		expectedStatus := http.StatusOK
		if partBytes > 0 {
			expectedStatus = http.StatusPartialContent
		}
		cl, clErr := strconv.ParseInt(resp.Header.Get("Content-Length"), 10, 64)
		expectedRange := fmt.Sprintf("bytes %d-%d/%d", first, last, file.size)
		if resp.StatusCode != expectedStatus || clErr != nil || cl != partBytes ||
			(partBytes > 0 && resp.Header.Get("Content-Range") != expectedRange) {
			_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4<<10))
			_ = resp.Body.Close()
			return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "remoteFileChanged"}
		}
		return resp, nil
	}

	split := r.Method == http.MethodGet && file.versioned && length > upstreamRangeBytes
	firstEnd := br.End
	if split {
		firstEnd = br.Start + upstreamRangeBytes - 1
	}

	firstResp, herr := fetchPart(br.Start, firstEnd)
	if herr != nil {
		return herr
	}
	etag := firstResp.Header.Get("ETag")
	if split && etag == "" {
		_ = firstResp.Body.Close()
		return &auth.HTTPError{Status: http.StatusBadGateway, Message: "remoteFileChanged"}
	}

	rv.mu.Lock()
	if g, exists := rv.grants[sessionID]; exists {
		g.touched = rv.now()
	}
	rv.mu.Unlock()

	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Accept-Ranges", "bytes")
	w.Header().Set("Content-Length", strconv.FormatInt(length, 10))
	if br.Partial {
		w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", br.Start, br.End, file.size))
		w.WriteHeader(http.StatusPartialContent)
	} else {
		w.WriteHeader(http.StatusOK)
	}

	if bodyless || length == 0 {
		_ = firstResp.Body.Close()
		return nil
	}

	streamExact := func(body io.ReadCloser, expected int64) error {
		defer body.Close()
		buf := make([]byte, StreamChunkBytes)
		var written int64
		for {
			n, rerr := body.Read(buf)
			if n > 0 {
				if written+int64(n) > expected {
					return errors.New("remoteFileChanged")
				}
				if _, werr := w.Write(buf[:n]); werr != nil {
					return werr
				}
				written += int64(n)
			}
			if rerr != nil {
				if errors.Is(rerr, io.EOF) {
					break
				}
				return rerr
			}
		}
		if written != expected {
			return errors.New("remoteFileChanged")
		}
		return nil
	}

	if err := streamExact(firstResp.Body, firstEnd-br.Start+1); err != nil {
		panic(http.ErrAbortHandler)
	}

	for offset := firstEnd + 1; offset <= br.End; {
		last := offset + upstreamRangeBytes - 1
		if last > br.End {
			last = br.End
		}
		nextResp, nherr := fetchPart(offset, last)
		if nherr != nil {
			panic(http.ErrAbortHandler)
		}
		if nextResp.Header.Get("ETag") != etag {
			_ = nextResp.Body.Close()
			panic(http.ErrAbortHandler)
		}
		if err := streamExact(nextResp.Body, last-offset+1); err != nil {
			panic(http.ErrAbortHandler)
		}
		offset = last + 1
	}
	return nil
}

func (rv *RemoteViewer) expireLocked(cancels *[]context.CancelFunc) {
	now := rv.now()
	kept := rv.grantOrder[:0]
	for _, id := range rv.grantOrder {
		g, ok := rv.grants[id]
		if !ok {
			continue
		}
		if now.Sub(g.touched) > DefaultIdleLifetime {
			*cancels = append(*cancels, g.cancel)
			delete(rv.grants, id)
			continue
		}
		kept = append(kept, id)
	}
	rv.grantOrder = kept
}

func buildRemoteFileURL(base, file string) string {
	q := url.Values{}
	q.Set("path", file)
	return base + "/viewer-file?" + q.Encode()
}

func validateRemotePath(value string) *auth.HTTPError {
	if len(value) > MaxPathLength || strings.ContainsRune(value, 0) || pathHasDotDot(value) ||
		remoteUNCPrefix.MatchString(value) ||
		!(strings.HasPrefix(value, "/") || remoteWinAbsPrefix.MatchString(value)) {
		return &auth.HTTPError{Status: http.StatusForbidden, Message: "remotePathInvalid"}
	}
	return nil
}

func newUUIDv4() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	return fmt.Sprintf("%08x-%04x-%04x-%04x-%012x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:16])
}
