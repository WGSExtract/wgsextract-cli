package server

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	toml "github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/viewer"
)

const (
	viewerChunkBytes       int64 = 64 << 10 // 64 KiB streaming chunk size
	maxViewerSettingsBytes int64 = 1 << 20  // 1 MiB cap for viewer settings TOML

	viewerReferenceTimeout      = 30 * time.Second
	viewerReferenceMaxStdout    = 65_536
	viewerReferenceMaxStderr    = 4096
	viewerMaxSupplementalTracks = 16
	viewerMaxContextLocusLen    = 128
)

var (
	viewerMaxFallbackBytes    = policy.Default().Limits.Viewer.MaxFallbackBytes
	viewerMaxClosedRangeBytes = policy.Default().Limits.Viewer.MaxClosedRangeBytes
)

var (
	httpByteRangeRe = regexp.MustCompile(`^bytes=([0-9]{0,20})-([0-9]{0,20})$`)
	viewerJobIDRe   = regexp.MustCompile(`^[A-Za-z0-9-]{1,128}$`)
)

// ParseByteRange parses a single HTTP Range header for viewer data responses.
// When bodyless is true (HEAD) or maxFallback/maxClosed are <= 0, size caps are lifted.
func ParseByteRange(header string, size int64, bodyless bool, maxFallback, maxClosed int64) (start, end int64, partial, ok bool) {
	if size < 0 {
		return 0, 0, false, false
	}
	if header == "" {
		if bodyless || maxFallback <= 0 || size <= maxFallback {
			return 0, size - 1, false, true
		}
		return 0, 0, false, false
	}
	m := httpByteRangeRe.FindStringSubmatch(header)
	if m == nil || (m[1] == "" && m[2] == "") || size == 0 {
		return 0, 0, false, false
	}
	var (
		hasFirst, hasLast bool
		first, last       int64
		err               error
	)
	if m[1] != "" {
		first, err = strconv.ParseInt(m[1], 10, 64)
		if err != nil || first < 0 {
			return 0, 0, false, false
		}
		hasFirst = true
	}
	if m[2] != "" {
		last, err = strconv.ParseInt(m[2], 10, 64)
		if err != nil || last < 0 {
			return 0, 0, false, false
		}
		hasLast = true
	}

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
		// Suffix range: bytes=-N
		if last == 0 {
			return 0, 0, false, false
		}
		start = size - last
		if start < 0 {
			start = 0
		}
		end = size - 1
	}

	if start < 0 || start > end || start >= size {
		return 0, 0, false, false
	}

	length := end - start + 1
	explicit := hasFirst && hasLast
	if !bodyless {
		limit := maxFallback
		if explicit {
			limit = maxClosed
		}
		if limit > 0 && length > limit {
			return 0, 0, false, false
		}
	}
	return start, end, true, true
}

func (s *Server) handleViewerFile(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer files are available on loopback only.", Code: "bad_host"}, true)
		return
	}
	if !s.cfg.ViewerFilesEnabled {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Viewer files are disabled.", Code: "not_found"}, true)
		return
	}
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Viewer files are read-only.", Code: "method_not_allowed"}, true)
		return
	}
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
		return
	}

	q := r.URL.Query()
	paths := q["path"]
	if len(paths) != 1 || len(q) != 1 || strings.TrimSpace(paths[0]) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Supply exactly one absolute file path.", Code: "usage"}, true)
		return
	}
	reqPath := paths[0]

	var allowedRoots []string
	var pinned []pinnedRoot
	if s.viewerRootsPinned {
		if len(s.pinnedViewerRoots) == 0 {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer path is outside allowed roots.", Code: "path_not_allowed"}, true)
			return
		}
		pinned = s.pinnedViewerRoots
	} else if len(s.pinnedViewerRoots) > 0 {
		pinned = s.pinnedViewerRoots
	} else {
		roots, err := s.fetchUpstreamAllowedPaths(r.Context())
		if err != nil {
			writeHTTPError(w, err, true)
			return
		}
		allowedRoots = roots
	}

	// Metadata-only cloud-offline check before opening file data.
	if onlineOnly, _ := s.checkPlatformOnlineOnly(r.Context(), reqPath); onlineOnly {
		writeHTTPError(w, &auth.HTTPError{
			Status:  defaultDesktopPolicy.OnlineOnlyRefusalHTTPStatus(),
			Message: fmt.Sprintf("Make %s available on this device first.", baseFileName(reqPath)),
			Code:    defaultDesktopPolicy.OnlineOnlyRefusalCode(),
		}, true)
		return
	}

	// strictShare=true on Windows refuses active writers (ERROR_SHARING_VIOLATION -> 409)
	// so deferred last-write timestamps cannot hide concurrent edits.
	f, id, _, err := openConfinedRegularFile(r.Context(), reqPath, allowedRoots, true, pinned)
	if err != nil {
		switch {
		case errors.Is(err, errFileOnlineOnly):
			writeHTTPError(w, &auth.HTTPError{
				Status:  defaultDesktopPolicy.OnlineOnlyRefusalHTTPStatus(),
				Message: fmt.Sprintf("Make %s available on this device first.", baseFileName(reqPath)),
				Code:    defaultDesktopPolicy.OnlineOnlyRefusalCode(),
			}, true)
		case errors.Is(err, errFileBusy):
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "Viewer file is busy; close writers and retry.", Code: "file_changed"}, true)
		case errors.Is(err, os.ErrNotExist):
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Viewer file does not exist.", Code: "not_found"}, true)
		case errors.Is(err, errNotRegularFile):
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer paths must be regular files.", Code: "not_regular"}, true)
		default:
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer path is outside allowed roots.", Code: "path_not_allowed"}, true)
		}
		return
	}
	defer f.Close()

	bodyless := r.Method == http.MethodHead
	etag := fileIdentityHexETag(id)
	rangeHdr, rangeValid := singleRangeHeader(r.Header)
	var (
		start, end  int64
		partial, ok bool
	)
	if rangeValid {
		start, end, partial, ok = ParseByteRange(rangeHdr, id.Size, bodyless, viewerMaxFallbackBytes, viewerMaxClosedRangeBytes)
	}

	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Accept-Ranges", "bytes")
	w.Header().Set("ETag", etag)

	if !ok {
		w.Header().Set("Content-Range", fmt.Sprintf("bytes */%d", id.Size))
		w.Header().Set("Content-Length", "0")
		w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
		return
	}

	var length int64
	if id.Size > 0 {
		length = end - start + 1
	}
	w.Header().Set("Content-Length", strconv.FormatInt(length, 10))
	if partial {
		w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", start, end, id.Size))
		w.WriteHeader(http.StatusPartialContent)
	} else {
		w.WriteHeader(http.StatusOK)
	}
	if bodyless || length == 0 {
		return
	}
	if err := streamCheckedRange(r.Context(), w, f, id, start, end, nil); err != nil {
		// Headers were already sent; force connection teardown on file change, revocation,
		// dataless policy failure, or read error so clients never accept a truncated range.
		panic(http.ErrAbortHandler)
	}
}

// --- Typed request/response structs for Genome Viewer & Remote Viewer routes ---

type viewerOpenRequest struct {
	Path   string   `json:"path"`
	Locus  string   `json:"locus,omitempty"`
	Tracks []string `json:"tracks,omitempty"`
	Build  *string  `json:"build,omitempty"`
}

type viewerOpenContextRequest struct {
	Source             string          `json:"source"`
	FileID             string          `json:"fileId,omitempty"`
	JobID              string          `json:"jobId,omitempty"`
	OutputIndex        *int            `json:"outputIndex,omitempty"`
	Locus              *string         `json:"locus,omitempty"`
	Build              *string         `json:"build,omitempty"`
	ApprovedOnlineOnly json.RawMessage `json:"approvedOnlineOnly,omitempty"`
}

type viewerCheckRequest struct {
	Paths []string `json:"paths"`
}

type viewerCloseRequest struct {
	ID string `json:"id"`
}

type viewerRsidRequest struct {
	ID   string `json:"id"`
	Rsid string `json:"rsid"`
}

type viewerAddTrackRequest struct {
	ID   string `json:"id"`
	Path string `json:"path"`
}

type viewerLibraryTrackItem struct {
	Name   string `json:"name"`
	Path   string `json:"path"`
	Kind   string `json:"kind"`
	Build  string `json:"build,omitempty"`
	Status string `json:"status"`
}

type viewerLibraryTrackGroup struct {
	ID     string                   `json:"id"`
	Label  string                   `json:"label"`
	Tracks []viewerLibraryTrackItem `json:"tracks"`
}

type viewerLibraryTracksResponse struct {
	Truncated bool                      `json:"truncated"`
	Groups    []viewerLibraryTrackGroup `json:"groups"`
}

type viewerRemoteImportRequest struct {
	Title     string          `json:"title"`
	RequestID string          `json:"requestID"`
	Selection json.RawMessage `json:"selection,omitempty"`
}

type viewerRemoteOpenRequest struct {
	RequestID string `json:"requestID"`
	ID        string `json:"id"`
	Path      string `json:"path"`
	Index     string `json:"index"`
	Reference string `json:"reference"`
	Locus     string `json:"locus"`
	Confirmed bool   `json:"confirmed"`
}

type viewerOKResponse struct {
	OK bool `json:"ok"`
}

type viewerPickerResponse struct {
	Picker string `json:"picker"`
}

type viewerBrowseSelection struct {
	Root string `json:"root"`
	Path string `json:"path"`
}

type viewerNativePickerResult struct {
	Cancelled bool   `json:"cancelled"`
	Path      string `json:"path"`
	Error     string `json:"error"`
}

type viewerBundleStateDoc struct {
	ConfigFilePaths struct {
		WGSSettings string `json:"wgs_settings"`
	} `json:"configFilePaths"`
}

type viewerSettingsTOML struct {
	MyGenomesLibrary       string   `toml:"mygenomes_library"`
	ReferenceLibrary       string   `toml:"reference_library"`
	ReferenceGenomeLibrary string   `toml:"reference_genome_library"`
	ServerAllowedPaths     []string `toml:"server_allowed_paths"`
	OutputDirectory        string   `toml:"output_directory"`
}

type viewerLibraryKeyPayload struct {
	BundleRoot         string   `json:"bundleRoot"`
	Config             string   `json:"config"`
	Roots              []string `json:"roots"`
	ServerAllowedPaths []string `json:"serverAllowedPaths"`
	OutputDirectory    string   `json:"outputDirectory"`
}

func requireViewerLoopback(r *http.Request, listenPort int) *auth.HTTPError {
	if !auth.IsLocalDesktopRequest(r, listenPort) {
		return &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer files are available on loopback only."}
	}
	return nil
}

func (s *Server) requireRemoteViewerBundle(ctx context.Context, r *http.Request) (bundleSnapshot, *auth.HTTPError) {
	snap, herr := s.snapshotBundleForRequest(ctx, r)
	if herr != nil {
		return bundleSnapshot{}, herr
	}
	if snap.manifest == nil || snap.manifest.ID != "wgs-extract" {
		return bundleSnapshot{}, &auth.HTTPError{Status: http.StatusForbidden, Message: "remoteUnavailable"}
	}
	return snap, nil
}

func (s *Server) readViewerSettingsTOMLCached(ctx context.Context, configFile string) (viewerSettingsTOML, bool, error) {
	if configFile == "" {
		return viewerSettingsTOML{}, false, nil
	}
	var canonical string
	var missing bool
	var evalErr error
	scopeErr := dataless.WithoutRecall(func() error {
		c, err := filepath.EvalSymlinks(filepath.Clean(configFile))
		if err != nil {
			if viewer.IsMissingViewerPath(err) {
				missing = true
				return nil
			}
			evalErr = err
			return nil
		}
		canonical = filepath.Clean(c)
		return nil
	})
	if scopeErr != nil {
		return viewerSettingsTOML{}, false, scopeErr
	}
	if missing {
		return viewerSettingsTOML{}, false, nil
	}
	if evalErr != nil {
		return viewerSettingsTOML{}, false, evalErr
	}

	var parentFD *os.File
	var openErr error
	scopeErr = dataless.WithoutRecall(func() error {
		d, err := confined.OpenDirNoFollow(filepath.Dir(canonical))
		if err != nil {
			openErr = err
			return nil
		}
		parentFD = d
		return nil
	})
	if parentFD != nil {
		defer parentFD.Close()
	}
	if scopeErr != nil {
		return viewerSettingsTOML{}, false, scopeErr
	}
	if openErr != nil {
		if viewer.IsMissingViewerPath(openErr) {
			return viewerSettingsTOML{}, false, nil
		}
		return viewerSettingsTOML{}, false, openErr
	}

	base := filepath.Base(canonical)
	var preMeta confined.FileMeta
	var preErr error
	scopeErr = dataless.WithoutRecall(func() error {
		m, err := confined.StatChildNoFollow(parentFD, base)
		if err != nil {
			preErr = err
			return nil
		}
		preMeta = m
		return nil
	})
	if scopeErr != nil {
		return viewerSettingsTOML{}, false, scopeErr
	}
	if preErr != nil {
		if viewer.IsMissingViewerPath(preErr) {
			return viewerSettingsTOML{}, false, nil
		}
		return viewerSettingsTOML{}, false, preErr
	}
	if preMeta.IsSymlink {
		return viewerSettingsTOML{}, false, confined.ErrSymlink
	}
	if !preMeta.IsRegular {
		return viewerSettingsTOML{}, false, confined.ErrNotRegular
	}
	if preMeta.IsOnlineOnly {
		return viewerSettingsTOML{}, false, confined.ErrOnlineOnly
	}
	if preMeta.Size > maxViewerSettingsBytes {
		return viewerSettingsTOML{}, false, confined.ErrTooLarge
	}
	if online, oerr := s.checkPlatformOnlineOnly(ctx, canonical); oerr != nil || online {
		return viewerSettingsTOML{}, false, confined.ErrOnlineOnly
	}

	stamp := stampFromMeta(preMeta)
	var raw []byte
	var handleMeta confined.FileMeta
	var stable bool
	var readErr error
	scopeErr = dataless.WithoutRecall(func() error {
		f, err := confined.OpenChildFileNoFollow(parentFD, base, false)
		if err != nil {
			readErr = err
			return nil
		}
		defer f.Close()
		meta, merr := confined.FileHandleMeta(f)
		if merr != nil {
			readErr = merr
			return nil
		}
		if !meta.IsRegular {
			readErr = confined.ErrNotRegular
			return nil
		}
		if meta.IsOnlineOnly {
			readErr = confined.ErrOnlineOnly
			return nil
		}
		if meta.Size > maxViewerSettingsBytes {
			readErr = confined.ErrTooLarge
			return nil
		}
		buf, rerr := io.ReadAll(io.LimitReader(f, maxViewerSettingsBytes+1))
		if rerr != nil {
			readErr = rerr
			return nil
		}
		if int64(len(buf)) > maxViewerSettingsBytes {
			readErr = confined.ErrTooLarge
			return nil
		}
		if s.onSettingsReadComplete != nil {
			s.onSettingsReadComplete("viewer_toml", canonical)
		}
		after, err := confined.FileHandleMeta(f)
		stable = err == nil && stampFromMeta(after) == stampFromMeta(meta) && !after.IsOnlineOnly
		handleMeta = meta
		raw = buf
		return nil
	})
	if scopeErr != nil {
		return viewerSettingsTOML{}, false, scopeErr
	}
	if readErr != nil {
		if viewer.IsMissingViewerPath(readErr) {
			return viewerSettingsTOML{}, false, nil
		}
		return viewerSettingsTOML{}, false, readErr
	}

	digest := sha256.Sum256(raw)
	if cached, ok := s.settingsCache.getViewerTOML(canonical, stampFromMeta(handleMeta), digest); stable && ok {
		return cached, true, nil
	}
	if s.onSettingsDiskRead != nil {
		s.onSettingsDiskRead("viewer_toml", canonical)
	}
	var parsed viewerSettingsTOML
	if len(raw) > 0 {
		if uerr := toml.Unmarshal(raw, &parsed); uerr != nil {
			return viewerSettingsTOML{}, false, uerr
		}
	}
	if stable && stampFromMeta(handleMeta) == stamp {
		s.settingsCache.putViewerTOML(canonical, stamp, digest, parsed)
	}
	return parsed, true, nil
}

func (s *Server) readViewerBundleSavedConfigPath(ctx context.Context, bundleRoot string) string {
	if bundleRoot == "" {
		return ""
	}
	meta, canonicalRoot, serr := confined.StatEntryInRootNoFollow(bundleRoot, bundleStateFileName)
	if serr != nil || !meta.IsRegular || meta.IsSymlink || meta.IsOnlineOnly || meta.Size > maxBundleStateBytes {
		return ""
	}
	cacheKey := filepath.Join(canonicalRoot, bundleStateFileName)
	if online, oerr := s.checkPlatformOnlineOnly(ctx, cacheKey); oerr != nil || online {
		return ""
	}
	raw, handleMeta, stable, rerr := readCacheFile(canonicalRoot, bundleStateFileName, maxBundleStateBytes, func() {
		if s.onSettingsReadComplete != nil {
			s.onSettingsReadComplete("bundle_state", cacheKey)
		}
	})
	if rerr != nil {
		return ""
	}
	stamp := stampFromMeta(handleMeta)
	digest := sha256.Sum256(raw)
	if saved, ok := s.settingsCache.getBundleState(cacheKey, stamp, digest); stable && ok {
		return saved
	}
	if s.onSettingsDiskRead != nil {
		s.onSettingsDiskRead("bundle_state", cacheKey)
	}
	var st viewerBundleStateDoc
	if json.Unmarshal(raw, &st) != nil {
		return ""
	}
	saved := strings.TrimSpace(st.ConfigFilePaths.WGSSettings)
	if after, afterRoot, aerr := confined.StatEntryInRootNoFollow(bundleRoot, bundleStateFileName); stable && aerr == nil &&
		afterRoot == canonicalRoot &&
		after.IsRegular && !after.IsSymlink && !after.IsOnlineOnly && stampFromMeta(after) == stamp {
		s.settingsCache.putBundleState(cacheKey, stamp, digest, saved)
	}
	return saved
}

func (s *Server) resolveViewerLibraries(ctx context.Context, r *http.Request) (viewer.LibraryConfig, bundleSnapshot, *auth.HTTPError) {
	snap, herr := s.snapshotBundleForRequest(ctx, r)
	if herr != nil {
		return viewer.LibraryConfig{}, bundleSnapshot{}, herr
	}
	if snap.manifest == nil || snap.manifest.ID != "wgs-extract" {
		return viewer.LibraryConfig{}, bundleSnapshot{}, &auth.HTTPError{Status: http.StatusForbidden, Message: "The viewer requires the WGS Extract bundle."}
	}

	workspace := s.activeWorkspaceDir()
	if workspace == "" {
		workspace = snap.bundleRoot
	}
	appSupport := s.cfg.AppSupportDir
	if appSupport == "" {
		appSupport = runner.AppSupportDirectory()
	}

	savedConfigPath := s.readViewerBundleSavedConfigPath(ctx, snap.bundleRoot)

	var configFile string
	if ctrl, cerr := runner.FindConfigEditorControl(snap.manifest, "wgs_settings"); cerr == nil && ctrl != nil {
		resolved, cherr := resolveClassicConfigPath(ctrl, savedConfigPath, snap.bundleRoot, workspace, appSupport)
		if cherr != nil {
			return viewer.LibraryConfig{}, bundleSnapshot{}, cherr
		}
		configFile = resolved
	} else {
		configFile = s.activeConfigFilePath()
	}

	var settings viewerSettingsTOML
	if configFile != "" {
		parsed, _, rerr := s.readViewerSettingsTOMLCached(ctx, configFile)
		if rerr != nil {
			return viewer.LibraryConfig{}, bundleSnapshot{}, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read viewer settings."}
		}
		settings = parsed
	}

	configured := func(val, fallback string) string {
		target := strings.TrimSpace(val)
		if target == "" {
			target = fallback
		}
		expanded := runner.ExpandPathTokens(target, snap.bundleRoot, workspace, appSupport, configFile)
		if filepath.IsAbs(expanded) {
			return filepath.Clean(expanded)
		}
		return filepath.Clean(filepath.Join(workspace, expanded))
	}

	genomes := configured(settings.MyGenomesLibrary, filepath.Join(workspace, "mygenomes"))
	reference := configured(settings.ReferenceLibrary, filepath.Join(workspace, "reference"))
	defaultRefGenomes := filepath.Join(reference, "genomes")
	if strings.EqualFold(filepath.Base(reference), "reference") {
		defaultRefGenomes = filepath.Join(filepath.Dir(reference), "genomes")
	}
	referenceGenomes := configured(settings.ReferenceGenomeLibrary, defaultRefGenomes)

	referenceRoots := []string{reference, referenceGenomes}
	roots := []string{genomes, reference, referenceGenomes}

	keyBytes, _ := json.Marshal(viewerLibraryKeyPayload{
		BundleRoot:         snap.bundleRoot,
		Config:             configFile,
		Roots:              roots,
		ServerAllowedPaths: settings.ServerAllowedPaths,
		OutputDirectory:    settings.OutputDirectory,
	})

	return viewer.LibraryConfig{
		ConfigPath:     configFile,
		Roots:          roots,
		ReferenceRoot:  reference,
		ReferenceRoots: referenceRoots,
		GenomeRoots:    []string{genomes},
		Key:            string(keyBytes),
	}, snap, nil
}

func replaceViewerWorkspaceToken(value, token, replacement string) string {
	if !strings.Contains(value, token) || replacement == "" {
		return value
	}
	sep := string(filepath.Separator)
	withSep := replacement
	if !strings.HasSuffix(withSep, "/") && !strings.HasSuffix(withSep, "\\") {
		withSep += sep
	}
	var b strings.Builder
	for {
		idx := strings.Index(value, token)
		if idx < 0 {
			b.WriteString(value)
			break
		}
		b.WriteString(value[:idx])
		rest := value[idx+len(token):]
		trimmed := strings.TrimLeft(rest, `/\`)
		if len(trimmed) < len(rest) {
			b.WriteString(withSep)
			value = trimmed
		} else {
			b.WriteString(replacement)
			value = rest
		}
	}
	out := b.String()
	if sep == `\` {
		out = strings.ReplaceAll(out, "/", `\`)
	}
	return out
}

func (s *Server) expandViewerPath(raw, bundleRoot string) string {
	out := replaceViewerWorkspaceToken(raw, "{{bundleWorkspace}}", bundleRoot)
	out = replaceViewerWorkspaceToken(out, "{{usersWorkspace}}", s.activeWorkspaceDir())
	return out
}

func (s *Server) viewerReferenceResolver(bundleRoot string) viewer.ReferenceResolverFunc {
	if s.cfg.ViewerReferenceResolver != nil {
		return s.cfg.ViewerReferenceResolver
	}
	return func(ctx context.Context, args []string) (*viewer.ReferenceResult, error) {
		appSupport := s.cfg.AppSupportDir
		if appSupport == "" {
			appSupport = runner.AppSupportDirectory()
		}
		pyExec := s.cfg.PythonExecutable
		var activatedEnv []string
		if pyExec == "" {
			var resolveErr error
			pyExec, activatedEnv, resolveErr = jobs.ResolveInstalledRuntimePython(appSupport)
			if resolveErr != nil {
				return nil, jobsErrToHTTPError(resolveErr)
			}
		}
		baseEnv := activatedEnv
		if baseEnv == nil {
			baseEnv = os.Environ()
		}
		baseEnv = jobs.PythonBridgeEnv(baseEnv, pyExec)
		env := runner.MergeEnvironment(baseEnv, runner.BundleEnvironment(bundleRoot, s.activeWorkspaceDir(), appSupport))

		executable := ""
		runArgs := args
		pyScript := filepath.Join(bundleRoot, "scripts", "viewer_reference.py")
		if s.cfg.PythonExecutable != "" {
			if info, serr := os.Stat(pyScript); serr == nil && !info.IsDir() {
				executable = pyExec
				runArgs = append([]string{pyScript}, args...)
			}
		}
		if executable == "" {
			script, err := runner.ResolvePlatformScriptPath(filepath.Join(bundleRoot, "scripts", "viewer-reference.sh"), bundleRoot)
			if err != nil {
				return nil, err
			}
			executable = script
		}
		runCtx, cancel := context.WithTimeout(ctx, viewerReferenceTimeout)
		defer cancel()
		res, err := s.pm.Run(runCtx, executable, runArgs, runner.RunOptions{
			Cwd:            bundleRoot,
			Env:            env,
			MaxOutputBytes: viewerReferenceMaxStdout,
			MaxErrorBytes:  viewerReferenceMaxStderr,
		})
		if err != nil || res.ExitCode == nil || *res.ExitCode != 0 || res.StdoutTruncated {
			return nil, errors.New("headerToolMissing")
		}
		var parsed viewer.ReferenceResult
		if err := json.Unmarshal([]byte(res.Stdout), &parsed); err != nil {
			return nil, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Invalid local reference result."}
		}
		return &parsed, nil
	}
}

func (s *Server) writeViewerOpenResult(w http.ResponseWriter, res viewer.OpenResult) {
	if res.Session != nil {
		writeJSON(w, http.StatusOK, res.Session)
		return
	}
	if res.Problem != nil {
		writeJSON(w, http.StatusOK, res.Problem)
		return
	}
	writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Empty viewer result."}, false)
}

func writeViewerError(w http.ResponseWriter, err error) {
	var herr *auth.HTTPError
	if errors.As(err, &herr) && herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var mp *viewer.MissingPathError
	if errors.As(err, &mp) && mp != nil {
		writeHTTPError(w, mp.AsHTTPError(), false)
		return
	}
	if viewer.IsMissingViewerPath(err) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Viewer file not found."}, false)
		return
	}
	writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: err.Error()}, false)
}

func (s *Server) handleViewerOpen(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := requireViewerLoopback(r, info.listenPort); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	var body viewerOpenRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	for _, tr := range body.Tracks {
		if strings.TrimSpace(tr) == "" || len(tr) > viewer.MaxPathLength {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Viewer tracks must be local file paths."}, false)
			return
		}
	}
	if len(body.Tracks) > viewerMaxSupplementalTracks {
		writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "trackLimit"})
		return
	}
	build := ""
	if body.Build != nil {
		if !viewer.IsViewerBuild(*body.Build) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Viewer build must be hg19 or hg38."}, false)
			return
		}
		build = *body.Build
	}
	if strings.TrimSpace(body.Path) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a non-empty path."}, false)
		return
	}

	lib, snap, herr := s.resolveViewerLibraries(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	res, err := viewer.OpenLibraryViewer(r.Context(), viewer.OpenLibraryOptions{
		Requested:        body.Path,
		Locus:            body.Locus,
		TrackPaths:       body.Tracks,
		Build:            build,
		Library:          lib,
		Files:            s.viewerFiles,
		ExpandPath:       func(p string) string { return s.expandViewerPath(p, snap.bundleRoot) },
		CheckOnlineOnly:  s.checkPlatformOnlineOnly,
		ResolveReference: s.viewerReferenceResolver(snap.bundleRoot),
	})
	if err != nil {
		writeViewerError(w, err)
		return
	}
	s.writeViewerOpenResult(w, res)
}

func parseApprovedOnlineOnly(raw json.RawMessage) ([]string, bool, *auth.HTTPError) {
	trimmed := strings.TrimSpace(string(raw))
	if trimmed == "" || trimmed == "null" {
		if trimmed == "null" {
			return nil, false, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid online-only approvals."}
		}
		return nil, false, nil
	}
	var list []string
	if err := json.Unmarshal(raw, &list); err != nil {
		return nil, false, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid online-only approvals."}
	}
	for _, file := range list {
		if len(file) > viewer.MaxPathLength || strings.ContainsRune(file, 0) || !filepath.IsAbs(file) {
			return nil, false, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid online-only approvals."}
		}
	}
	if len(list) > viewer.MaxApprovedOnlineOnly {
		return nil, true, nil
	}
	return list, false, nil
}

func jobResultSampleTrack(res *jobResultSnapshot) string {
	if res == nil {
		return ""
	}
	var fallback string
	for _, inp := range res.Inputs {
		if inp.Role != "input" || (inp.Exists != nil && !*inp.Exists) || !viewer.IsViewerTrack(inp.Path) {
			continue
		}
		if viewer.IsAlignmentTrack(inp.Path) {
			return inp.Path
		}
		if fallback == "" {
			fallback = inp.Path
		}
	}
	return fallback
}

func jobResultViewerLocus(res *jobResultSnapshot, output *jobFileRecord) string {
	var candidate string
	if output != nil && output.Metrics != nil && output.Metrics.Locus != "" {
		candidate = output.Metrics.Locus
	} else if res != nil && res.Metrics != nil {
		if raw, ok := res.Metrics["locus"].(string); ok {
			candidate = raw
		}
	}
	if candidate == "" {
		return ""
	}
	loc, err := viewer.LocalViewerLocus(candidate)
	if err != nil {
		return ""
	}
	return loc
}

func (s *Server) handleViewerOpenContext(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := requireViewerLoopback(r, info.listenPort); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	var body viewerOpenContextRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	isLibrary := body.Source == "library" && sha256HexRe.MatchString(body.FileID)
	validJob := viewerJobIDRe.MatchString(body.JobID)
	isJobInput := body.Source == "job-input" && validJob
	isResult := body.Source == "result" && validJob && body.OutputIndex != nil && *body.OutputIndex >= 0
	if !isLibrary && !isResult && !isJobInput {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid viewer selection."}, false)
		return
	}
	position := ""
	if body.Locus != nil {
		if len(*body.Locus) > viewerMaxContextLocusLen {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid viewer locus."}, false)
			return
		}
		position = *body.Locus
	}
	build := ""
	if body.Build != nil {
		if !viewer.IsViewerBuild(*body.Build) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid viewer build."}, false)
			return
		}
		build = *body.Build
	}
	approvals, tooManyApprovals, herr := parseApprovedOnlineOnly(body.ApprovedOnlineOnly)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	lib, snap, herr := s.resolveViewerLibraries(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if tooManyApprovals {
		writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "onlineOnlyTooMany"})
		return
	}

	approvedSet := make(map[string]struct{}, len(approvals))
	for _, p := range approvals {
		approvedSet[p] = struct{}{}
	}

	lease := s.acquireRequestWorkspace(w, false)
	if lease == nil {
		return
	}
	defer lease.Release()
	ws := lease.mustSnapshot()
	if ws.upstream == nil && ws.nativeJobs == nil && ws.nativeLibrary == nil {
		writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "libraryUnavailable"})
		return
	}

	ctx := r.Context()
	var (
		input  string
		output *jobFileRecord
	)
	if isLibrary {
		libSnap, lerr := s.readLibrarySnapshotWithSnapshot(ctx, ws)
		if lerr != nil {
			writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "libraryUnavailable"})
			return
		}
		var matched *libraryFileEntry
		for _, person := range libSnap.People {
			if person.Removed {
				continue
			}
			for i := range person.Files {
				if person.Files[i].ID == body.FileID {
					entry := person.Files[i]
					matched = &entry
					break
				}
			}
			if matched != nil {
				break
			}
		}
		if matched == nil {
			for i := range libSnap.Unassigned {
				if libSnap.Unassigned[i].ID == body.FileID {
					entry := libSnap.Unassigned[i]
					matched = &entry
					break
				}
			}
		}
		if matched != nil {
			if matched.Status == "being_made" {
				writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "trackUnavailable"})
				return
			}
			if matched.Status == "online_only" && matched.Location != "" {
				if _, ok := approvedSet[matched.Location]; !ok {
					writeJSON(w, http.StatusOK, viewer.ProblemResult{
						Problem:         "trackOnlineOnly",
						FileName:        filepath.Base(matched.Location),
						OnlineOnlyPaths: []string{matched.Location},
					})
					return
				}
			}
			input = matched.Location
		}
	} else {
		job, jerr := s.readJobSnapshotWithSnapshot(ctx, ws, body.JobID, false)
		if jerr != nil {
			code := "libraryUnavailable"
			if jerr.Status == http.StatusNotFound {
				code = "trackMissing"
			}
			writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: code})
			return
		}
		switch job.Status {
		case "succeeded", "failed", "cancelled", "interrupted":
		default:
			writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "trackUnavailable"})
			return
		}
		if job.ID != body.JobID {
			writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "trackUnavailable"})
			return
		}
		if isResult && job.Result != nil && *body.OutputIndex < len(job.Result.Outputs) {
			rec := job.Result.Outputs[*body.OutputIndex]
			output = &rec
			if position == "" {
				position = jobResultViewerLocus(job.Result, output)
			}
		} else if isJobInput && job.Result != nil {
			trackPath := jobResultSampleTrack(job.Result)
			for i := range job.Result.Inputs {
				f := job.Result.Inputs[i]
				if f.Role == "input" && f.Path == trackPath && (f.Exists == nil || *f.Exists) {
					rec := f
					output = &rec
					break
				}
			}
		}
		if output != nil && (output.Exists == nil || *output.Exists) {
			input = output.Path
		}
	}

	if input == "" {
		writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "trackMissing"})
		return
	}
	if !viewer.IsLocalViewerPath(input) {
		writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "trackDenied"})
		return
	}

	roots, rerr := s.allowedPathsWithSnapshot(ctx, ws)
	if rerr != nil {
		writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "libraryUnavailable"})
		return
	}
	scope, err := viewer.NewScope(roots)
	if err != nil {
		writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "libraryUnavailable"})
		return
	}
	requested, err := scope.Authorize(input, false)
	if err != nil {
		if viewer.IsMissingViewerPath(err) {
			writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "trackMissing"})
			return
		}
		var aerr *auth.HTTPError
		if errors.As(err, &aerr) && aerr.Status == http.StatusForbidden {
			writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "trackDenied"})
			return
		}
		writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "libraryUnavailable"})
		return
	}

	var savedTime int64
	var hasSavedTime bool
	if output != nil && output.Mtime != nil {
		savedTime, hasSavedTime = viewer.RecordedTime(*output.Mtime)
	}

	scopedPath := func(file string) (string, error) {
		canonical, aerr := scope.Authorize(file, file != requested)
		if aerr != nil {
			return "", aerr
		}
		if file == requested && output != nil {
			var meta confined.FileMeta
			var statErr error
			scopeErr := dataless.WithoutRecall(func() error {
				m, serr := confined.StatInDirNoFollow(filepath.Dir(canonical), filepath.Base(canonical))
				if serr != nil {
					statErr = serr
					return nil
				}
				meta = m
				return nil
			})
			if scopeErr != nil {
				return "", scopeErr
			}
			if statErr != nil {
				return "", statErr
			}
			if meta.IsSymlink || !meta.IsRegular {
				return "", &auth.HTTPError{Status: http.StatusForbidden, Message: "trackDenied"}
			}
			expectedPath := output.Path
			if output.CanonicalPath != nil && *output.CanonicalPath != "" {
				expectedPath = *output.CanonicalPath
			}
			same, serr := viewer.SameViewerOutput(expectedPath, canonical)
			if serr != nil {
				return "", serr
			}
			sizeMismatch := output.SizeBytes != nil && meta.Size != *output.SizeBytes
			if !same || sizeMismatch || !viewer.MatchesRecordedMtime(meta.MtimeNs, savedTime, hasSavedTime) {
				return "", &auth.HTTPError{Status: http.StatusConflict, Message: "trackChanged"}
			}
		}
		return canonical, nil
	}
	verifyTrack := func(ctx context.Context, canonical string, f *os.File, meta confined.FileMeta) error {
		// Reading an online-only file would download it.
		if canonical != requested || output == nil || output.Fingerprint == "" || meta.IsOnlineOnly {
			return nil
		}
		if fingerprint, ok := pinnedWGSEFP1(ctx, f, metaToIdentity(meta)); !ok || fingerprint != output.Fingerprint {
			return &auth.HTTPError{Status: http.StatusConflict, Message: "trackChanged"}
		}
		return nil
	}

	isCurrent := func() bool {
		if ctx.Err() != nil {
			return false
		}
		s.bundleMu.RLock()
		changing := s.setupContextChanging
		s.bundleMu.RUnlock()
		if changing || !s.isCurrentWorkspace(ws.generation) {
			return false
		}
		curLib, _, lerr := s.resolveViewerLibraries(ctx, r)
		return lerr == nil && curLib.Key == lib.Key
	}

	if !isCurrent() {
		writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "libraryUnavailable"})
		return
	}

	_, approvedInput := approvedSet[input]
	_, approvedRequested := approvedSet[requested]
	trackApproved := approvedInput || approvedRequested

	if !isLibrary && !trackApproved {
		if online, oerr := s.checkPlatformOnlineOnly(ctx, requested); oerr != nil || online {
			writeJSON(w, http.StatusOK, viewer.ProblemResult{
				Problem:         "trackOnlineOnly",
				FileName:        filepath.Base(requested),
				OnlineOnlyPaths: []string{requested},
			})
			return
		}
		if libSnap, lerr := s.readLibrarySnapshotWithSnapshot(ctx, ws); lerr == nil && libSnap != nil {
			var known []libraryFileEntry
			for _, person := range libSnap.People {
				known = append(known, person.Files...)
			}
			known = append(known, libSnap.Unassigned...)
			known = append(known, libSnap.Unlisted...)
			for _, cand := range known {
				if cand.Status == "online_only" && cand.Location != "" {
					if same, _ := viewer.SameViewerOutput(cand.Location, requested); same {
						writeJSON(w, http.StatusOK, viewer.ProblemResult{
							Problem:         "trackOnlineOnly",
							FileName:        filepath.Base(requested),
							OnlineOnlyPaths: []string{requested},
						})
						return
					}
				}
			}
		}
	}

	forwardApprovals := make([]string, 0, len(approvals)+1)
	seenFwd := make(map[string]struct{}, len(approvals)+1)
	for _, p := range approvals {
		if _, dup := seenFwd[p]; !dup {
			seenFwd[p] = struct{}{}
			forwardApprovals = append(forwardApprovals, p)
		}
	}
	if trackApproved {
		if _, dup := seenFwd[requested]; !dup {
			forwardApprovals = append(forwardApprovals, requested)
		}
	}

	opened, err := viewer.OpenLibraryViewer(ctx, viewer.OpenLibraryOptions{
		Requested:          requested,
		Locus:              position,
		Build:              build,
		Library:            lib,
		Files:              s.viewerFiles,
		Scope:              scopedPath,
		ApprovedOnlineOnly: forwardApprovals,
		ExpandPath:         func(p string) string { return s.expandViewerPath(p, snap.bundleRoot) },
		CheckOnlineOnly:    s.checkPlatformOnlineOnly,
		ResolveReference:   s.viewerReferenceResolver(snap.bundleRoot),
		VerifyTrack:        verifyTrack,
	})
	if err != nil {
		if viewer.IsMissingViewerPath(err) {
			writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "trackMissing"})
			return
		}
		var aerr *auth.HTTPError
		if errors.As(err, &aerr) {
			if aerr.Code == "setup_required" {
				writeHTTPError(w, aerr, true)
				return
			}
			if aerr.Status == http.StatusForbidden {
				writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "trackDenied"})
				return
			}
			if aerr.Message == "trackChanged" {
				writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "trackChanged"})
				return
			}
		}
		writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "libraryUnavailable"})
		return
	}

	if opened.Session != nil {
		if !isCurrent() {
			s.viewerFiles.Revoke(opened.Session.ID)
			writeJSON(w, http.StatusOK, viewer.ProblemResult{Problem: "libraryUnavailable"})
			return
		}
	}
	s.writeViewerOpenResult(w, opened)
}

func (s *Server) handleViewerCheck(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := requireViewerLoopback(r, info.listenPort); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	var body viewerCheckRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Paths == nil || len(body.Paths) > viewerMaxSupplementalTracks {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Viewer checks take up to 16 local file paths."}, false)
		return
	}
	for _, p := range body.Paths {
		if strings.TrimSpace(p) == "" || len(p) > viewer.MaxPathLength {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Viewer checks take up to 16 local file paths."}, false)
			return
		}
	}

	lib, snap, herr := s.resolveViewerLibraries(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	tracks, err := viewer.CheckLibraryTracks(body.Paths, lib, func(p string) string { return s.expandViewerPath(p, snap.bundleRoot) })
	if err != nil {
		writeViewerError(w, err)
		return
	}
	writeJSON(w, http.StatusOK, viewer.TrackCheckResponse{Tracks: tracks})
}

func (s *Server) handleViewerClose(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body viewerCloseRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if strings.TrimSpace(body.ID) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a non-empty id."}, false)
		return
	}
	s.viewerFiles.Revoke(body.ID)
	s.remoteViewer.Revoke(body.ID)
	writeJSON(w, http.StatusOK, viewerOKResponse{OK: true})
}

func (s *Server) handleViewerRsid(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := requireViewerLoopback(r, info.listenPort); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body viewerRsidRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if strings.TrimSpace(body.ID) == "" || strings.TrimSpace(body.Rsid) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected id and rsid."}, false)
		return
	}
	lib, _, herr := s.resolveViewerLibraries(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	idx := s.viewerFiles.RsidIndexFor(body.ID, lib.Key)
	if idx == nil {
		writeJSON(w, http.StatusOK, viewer.RsidLookupResult{Problem: "rsidSearchUnavailable"})
		return
	}
	writeJSON(w, http.StatusOK, viewer.LookupRsid(idx, body.Rsid, lib.ReferenceRoots))
}

func viewerTrackKindForName(name string) string {
	lower := strings.ToLower(name)
	switch {
	case strings.HasSuffix(lower, ".bam"):
		return "BAM"
	case strings.HasSuffix(lower, ".cram"):
		return "CRAM"
	case strings.HasSuffix(lower, ".g.vcf.gz") || strings.HasSuffix(lower, ".g.vcf.bgz") || strings.HasSuffix(lower, ".gvcf.gz") || strings.HasSuffix(lower, ".gvcf.bgz"):
		return "gVCF"
	case strings.HasSuffix(lower, ".vcf.gz") || strings.HasSuffix(lower, ".vcf.bgz"):
		return "VCF"
	case strings.HasSuffix(lower, ".cfa") || strings.HasSuffix(lower, ".cfa.gz") || strings.HasSuffix(lower, ".cfa.bgz") || strings.HasSuffix(lower, ".bfa") || strings.HasSuffix(lower, ".bfa.gz") || strings.HasSuffix(lower, ".bfa.bgz"):
		return "cFASTA"
	case strings.HasSuffix(lower, ".bed") || strings.HasSuffix(lower, ".bed.gz"):
		return "BED"
	case strings.HasSuffix(lower, ".bedgraph") || strings.HasSuffix(lower, ".bedgraph.gz"):
		return "bedGraph"
	case strings.HasSuffix(lower, ".bw") || strings.HasSuffix(lower, ".bigwig"):
		return "bigWig"
	default:
		return ""
	}
}

var statViewerTrack = confined.StatPath

// Case-folded collisions are aliases only when the filesystem identifies the same file.
// This preserves distinct names on case-sensitive volumes without duplicating aliases.
func viewerTrackAlreadySeen(seen map[string][]string, path string) bool {
	key := strings.ToLower(filepath.Clean(path))
	for _, previous := range seen[key] {
		if previous == path {
			return true
		}
		currentInfo, currentErr := statViewerTrack(path, true)
		previousInfo, previousErr := statViewerTrack(previous, true)
		if currentErr == nil && previousErr == nil && currentInfo.SameObject(previousInfo) {
			return true
		}
	}
	seen[key] = append(seen[key], path)
	return false
}

func collectOverlayTracksInDir(dir string, seen map[string][]string, existing []viewerLibraryTrackItem) []viewerLibraryTrackItem {
	if dir == "" {
		return existing
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return existing
	}
	for _, entry := range entries {
		if entry.IsDir() {
			continue
		}
		name := entry.Name()
		kind := viewerTrackKindForName(name)
		if kind != "BED" && kind != "bedGraph" && kind != "bigWig" {
			continue
		}
		full := filepath.Clean(filepath.Join(dir, name))
		if viewerTrackAlreadySeen(seen, full) {
			continue
		}
		existing = append(existing, viewerLibraryTrackItem{
			Name:   name,
			Path:   full,
			Kind:   kind,
			Status: "ready",
		})
	}
	return existing
}

func (s *Server) handleViewerLibraryTracks(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := requireViewerLoopback(r, info.listenPort); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var ignored struct{}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &ignored); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	libCfg, _, herr := s.resolveViewerLibraries(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	lease := s.acquireRequestWorkspace(w, false)
	if lease == nil {
		return
	}
	defer lease.Release()
	ws := lease.mustSnapshot()
	groups := make([]viewerLibraryTrackGroup, 0)
	truncated := false
	seen := make(map[string][]string)

	addLibraryFiles := func(files []library.LibraryFile, extraDirs map[string]struct{}) []viewerLibraryTrackItem {
		items := make([]viewerLibraryTrackItem, 0, len(files))
		for _, f := range files {
			loc := strings.TrimSpace(f.Location)
			if loc == "" {
				continue
			}
			kind := viewerTrackKindForName(f.Name)
			if kind == "" {
				continue
			}
			clean := filepath.Clean(loc)
			if viewerTrackAlreadySeen(seen, clean) {
				continue
			}
			extraDirs[filepath.Dir(clean)] = struct{}{}
			items = append(items, viewerLibraryTrackItem{
				Name:   f.Name,
				Path:   clean,
				Kind:   kind,
				Build:  f.Build,
				Status: string(f.Status),
			})
		}
		return items
	}

	if ws.nativeLibrary != nil {
		var jobEpoch uint64
		if ws.nativeJobs != nil {
			jobEpoch = ws.nativeJobs.FinishedGeneration()
		}
		// Request the desktop-detail projection (IncludeUnlisted: true) so person/file
		// Location fields are populated, while continuing to omit snap.Unlisted below.
		snap, _, err := ws.nativeLibrary.SnapshotWithStale(r.Context(), library.SnapshotOptions{
			IncludeUnlisted: true,
			RedactRemote:    false,
			JobEpoch:        jobEpoch,
		}, true)
		if err == nil && snap != nil {
			truncated = snap.Truncated
			for _, person := range snap.People {
				dirs := make(map[string]struct{})
				if person.Location != "" {
					dirs[filepath.Clean(person.Location)] = struct{}{}
				}
				items := addLibraryFiles(person.Files, dirs)
				for dir := range dirs {
					items = collectOverlayTracksInDir(dir, seen, items)
				}
				if len(items) == 0 {
					continue
				}
				sort.Slice(items, func(i, j int) bool {
					return strings.ToLower(items[i].Name) < strings.ToLower(items[j].Name)
				})
				label := strings.TrimSpace(person.Name)
				if label == "" {
					label = person.ID
				}
				groups = append(groups, viewerLibraryTrackGroup{
					ID:     person.ID,
					Label:  label,
					Tracks: items,
				})
			}
			unassignedDirs := make(map[string]struct{})
			unassigned := addLibraryFiles(snap.Unassigned, unassignedDirs)
			for _, root := range libCfg.GenomeRoots {
				unassigned = collectOverlayTracksInDir(root, seen, unassigned)
			}
			if len(unassigned) > 0 {
				sort.Slice(unassigned, func(i, j int) bool {
					return strings.ToLower(unassigned[i].Name) < strings.ToLower(unassigned[j].Name)
				})
				groups = append(groups, viewerLibraryTrackGroup{
					ID:     "unassigned",
					Label:  "Unassigned",
					Tracks: unassigned,
				})
			}
		}
	}

	if len(groups) == 0 {
		for _, root := range libCfg.GenomeRoots {
			if root == "" {
				continue
			}
			entries, err := os.ReadDir(root)
			if err != nil {
				continue
			}
			var rootItems []viewerLibraryTrackItem
			for _, entry := range entries {
				full := filepath.Join(root, entry.Name())
				if entry.IsDir() {
					subEntries, serr := os.ReadDir(full)
					if serr != nil {
						continue
					}
					var items []viewerLibraryTrackItem
					for _, sub := range subEntries {
						if sub.IsDir() {
							continue
						}
						kind := viewerTrackKindForName(sub.Name())
						if kind == "" {
							continue
						}
						p := filepath.Clean(filepath.Join(full, sub.Name()))
						if viewerTrackAlreadySeen(seen, p) {
							continue
						}
						items = append(items, viewerLibraryTrackItem{
							Name:   sub.Name(),
							Path:   p,
							Kind:   kind,
							Status: "ready",
						})
					}
					if len(items) > 0 {
						sort.Slice(items, func(i, j int) bool {
							return strings.ToLower(items[i].Name) < strings.ToLower(items[j].Name)
						})
						groups = append(groups, viewerLibraryTrackGroup{
							ID:     entry.Name(),
							Label:  entry.Name(),
							Tracks: items,
						})
					}
				} else {
					kind := viewerTrackKindForName(entry.Name())
					if kind == "" {
						continue
					}
					p := filepath.Clean(full)
					if viewerTrackAlreadySeen(seen, p) {
						continue
					}
					rootItems = append(rootItems, viewerLibraryTrackItem{
						Name:   entry.Name(),
						Path:   p,
						Kind:   kind,
						Status: "ready",
					})
				}
			}
			if len(rootItems) > 0 {
				sort.Slice(rootItems, func(i, j int) bool {
					return strings.ToLower(rootItems[i].Name) < strings.ToLower(rootItems[j].Name)
				})
				groups = append(groups, viewerLibraryTrackGroup{
					ID:     filepath.Base(root),
					Label:  filepath.Base(root),
					Tracks: rootItems,
				})
			}
		}
	}

	writeJSON(w, http.StatusOK, viewerLibraryTracksResponse{Groups: groups, Truncated: truncated})
}

func (s *Server) handleViewerAddTrack(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := requireViewerLoopback(r, info.listenPort); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body viewerAddTrackRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if strings.TrimSpace(body.ID) == "" || strings.TrimSpace(body.Path) == "" || len(body.Path) > viewer.MaxPathLength {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected session id and local track path."}, false)
		return
	}
	lib, snap, herr := s.resolveViewerLibraries(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	lease := s.acquireRequestWorkspace(w, false)
	if lease == nil {
		return
	}
	defer lease.Release()
	ws := lease.mustSnapshot()
	var trackAuth viewer.PathAuthorizer
	if allowedRoots, aerr := s.allowedPathsWithSnapshot(r.Context(), ws); aerr == nil && len(allowedRoots) > 0 {
		combined := make([]string, 0, len(allowedRoots)+len(lib.GenomeRoots))
		combined = append(combined, allowedRoots...)
		combined = append(combined, lib.GenomeRoots...)
		if scope, serr := viewer.NewScope(combined); serr == nil {
			trackAuth = func(file string) (string, error) {
				return scope.Authorize(file, true)
			}
		}
	}
	res, err := viewer.AddLibraryTrack(r.Context(), viewer.AddLibraryTrackOptions{
		SessionID:        body.ID,
		Path:             body.Path,
		Library:          lib,
		Files:            s.viewerFiles,
		TrackPath:        trackAuth,
		ExpandPath:       func(p string) string { return s.expandViewerPath(p, snap.bundleRoot) },
		CheckOnlineOnly:  s.checkPlatformOnlineOnly,
		ResolveReference: s.viewerReferenceResolver(snap.bundleRoot),
	})
	if err != nil {
		writeViewerError(w, err)
		return
	}
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleViewerRemoteStatus(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if _, herr := s.requireRemoteViewerBundle(r.Context(), r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var ignored struct{}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &ignored); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	status, herr := s.remoteViewer.Connection.Status()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	writeJSON(w, http.StatusOK, status)
}

func (s *Server) pickViewerFile(ctx context.Context, title string) (file string, cancelled bool, herr *auth.HTTPError) {
	q := url.Values{
		"kind":  {"file"},
		"title": {title},
	}
	pickerURL := fmt.Sprintf("http://127.0.0.1:%d/pick?%s", s.cfg.NativePickerPort, q.Encode())
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, pickerURL, nil)
	if err != nil {
		return "", false, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Failed to construct picker request."}
	}
	req.Header.Set(auth.APITokenHeader, s.cfg.APIToken)

	resp, err := s.pickerClient.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return "", true, nil
		}
		return "", false, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Native picker unavailable.", Code: "picker_unavailable"}
	}
	defer resp.Body.Close()

	raw, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return "", false, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Failed to read native picker response."}
	}
	var payload viewerNativePickerResult
	if err := json.Unmarshal(raw, &payload); err != nil {
		return "", false, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Invalid native picker response."}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		msg := payload.Error
		if msg == "" {
			msg = fmt.Sprintf("Native picker failed with HTTP %d", resp.StatusCode)
		}
		return "", false, &auth.HTTPError{Status: http.StatusBadGateway, Message: msg}
	}
	if payload.Cancelled || strings.TrimSpace(payload.Path) == "" {
		return "", true, nil
	}
	return payload.Path, false, nil
}

func findBrowseRootByID(allowedRoots []string, rootID string) (string, bool) {
	for _, root := range allowedRoots {
		sum := sha256.Sum256([]byte(root))
		if hex.EncodeToString(sum[:]) == rootID {
			return root, true
		}
	}
	return "", false
}

func (s *Server) resolveBrowseViewerImportSelection(ctx context.Context, ws workspaceSnapshot, rawSelection json.RawMessage) (rootDir string, relPath string, herr *auth.HTTPError) {
	var sel viewerBrowseSelection
	if err := json.Unmarshal(rawSelection, &sel); err != nil || !sha256LowerHexRe.MatchString(sel.Root) || sel.Path == "" {
		return "", "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid picker selection."}
	}
	parts := strings.Split(sel.Path, "/")
	for _, part := range parts {
		if part == "" || part == "." || part == ".." || strings.ContainsAny(part, "\\:\x00") {
			return "", "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid picker selection."}
		}
	}
	parentRel := ""
	if len(parts) > 1 {
		parentRel = strings.Join(parts[:len(parts)-1], "/")
	}

	var (
		entries      []browseEntry
		allowedRoots []string
	)
	if ws.nativeLibrary != nil {
		nativeListing, err := ws.nativeLibrary.Browse(ctx, sel.Root, parentRel, true)
		if err != nil {
			return "", "", &auth.HTTPError{Status: http.StatusForbidden, Message: "This selection is not available in the allowed folders."}
		}
		entries = make([]browseEntry, len(nativeListing.Entries))
		for i, e := range nativeListing.Entries {
			entries[i] = browseEntry{
				Root: e.Root,
				Path: e.Path,
				Name: e.Name,
				Kind: e.Kind,
			}
		}
		for _, raw := range ws.nativeLibrary.BrowseRoots() {
			if raw == "" {
				continue
			}
			if abs, aerr := filepath.Abs(raw); aerr == nil && isLocalAbsolutePath(abs) {
				allowedRoots = append(allowedRoots, filepath.Clean(abs))
			}
		}
	} else if ws.upstream != nil {
		browseQ := url.Values{
			"root":  {sel.Root},
			"path":  {parentRel},
			"files": {"all"},
		}
		var listing struct {
			Entries   []browseEntry `json:"entries"`
			Truncated bool          `json:"truncated"`
		}
		if uerr := s.readUpstreamJSONWithSnapshot(ctx, ws, "/v1/browse", browseQ.Encode(), &listing); uerr != nil {
			return "", "", uerr
		}
		roots, rerr := s.fetchUpstreamAllowedPathsWithSnapshot(ctx, ws)
		if rerr != nil {
			return "", "", rerr
		}
		entries = listing.Entries
		allowedRoots = roots
	} else {
		return "", "", &auth.HTTPError{Status: http.StatusForbidden, Message: "This selection is not available in the allowed folders."}
	}

	listed := false
	for _, entry := range entries {
		if entry.Root == sel.Root && entry.Path == sel.Path && entry.Kind == "file" {
			listed = true
			break
		}
	}
	if !listed {
		return "", "", &auth.HTTPError{Status: http.StatusForbidden, Message: "This selection is not available in the allowed folders."}
	}
	if _, ok := resolveBrowsePathFromRoots(allowedRoots, sel.Root, sel.Path); !ok {
		return "", "", &auth.HTTPError{Status: http.StatusForbidden, Message: "This selection is not available in the allowed folders."}
	}
	matchedRoot, ok := findBrowseRootByID(allowedRoots, sel.Root)
	if !ok {
		return "", "", &auth.HTTPError{Status: http.StatusForbidden, Message: "This selection is not available in the allowed folders."}
	}
	return matchedRoot, sel.Path, nil
}

func (s *Server) handleViewerRemoteImport(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := requireViewerLoopback(r, info.listenPort); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if _, herr := s.requireRemoteViewerBundle(r.Context(), r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	var body viewerRemoteImportRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if strings.TrimSpace(body.Title) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a non-empty title."}, false)
		return
	}

	trimmedSelection := strings.TrimSpace(string(body.Selection))
	hasSelection := len(trimmedSelection) > 0 && trimmedSelection != "null"
	lease := s.acquireRequestWorkspace(w, false)
	if lease == nil {
		return
	}
	defer lease.Release()
	ws := lease.mustSnapshot()
	hasJobServer := ws.upstream != nil || ws.nativeLibrary != nil || ws.nativeJobs != nil
	var pickerMode string
	if s.cfg.NativePickerPort <= 0 {
		if hasJobServer {
			pickerMode = "browse"
		} else {
			pickerMode = "manual"
		}
	}

	if !hasSelection && pickerMode != "" {
		writeJSON(w, http.StatusOK, viewerPickerResponse{Picker: pickerMode})
		return
	}
	// When a native picker is configured, never accept caller-supplied selection paths.
	if hasSelection && pickerMode == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid picker selection."}, false)
		return
	}

	owner := strings.TrimSpace(body.RequestID)
	if owner == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a non-empty requestID."}, false)
		return
	}

	generation, herr := s.remoteViewer.BeginImport(owner)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer s.remoteViewer.Connection.FinishImport(owner)

	stopCancel := context.AfterFunc(r.Context(), func() {
		s.remoteViewer.Connection.CancelImport(owner)
	})
	defer stopCancel()

	if r.Context().Err() != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "remoteConnectionChanged"}, false)
		return
	}

	var (
		file         string
		browseRoot   string
		browseRel    string
		usedNative   bool
		pickCanceled bool
	)
	switch {
	case !hasSelection:
		usedNative = true
		picked, cancelled, perr := s.pickViewerFile(r.Context(), body.Title)
		if perr != nil {
			writeHTTPError(w, perr, false)
			return
		}
		file = picked
		pickCanceled = cancelled
	case pickerMode == "browse":
		rootDir, relPath, berr := s.resolveBrowseViewerImportSelection(r.Context(), ws, body.Selection)
		if berr != nil {
			writeHTTPError(w, berr, false)
			return
		}
		if !s.isCurrentWorkspace(ws.generation) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again."}, false)
			return
		}
		browseRoot = rootDir
		browseRel = relPath
	case pickerMode == "manual":
		var typed string
		if err := json.Unmarshal(body.Selection, &typed); err != nil || strings.TrimSpace(typed) == "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Enter an absolute local path."}, false)
			return
		}
		if !viewer.IsLocalViewerPath(typed) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Enter an absolute local path."}, false)
			return
		}
		var isReg bool
		_ = dataless.WithoutRecall(func() error {
			if st, serr := os.Stat(typed); serr == nil && st.Mode().IsRegular() {
				isReg = true
			}
			return nil
		})
		if !isReg {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "The typed path does not match the requested file or folder."}, false)
			return
		}
		file = filepath.Clean(typed)
	default:
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid picker selection."}, false)
		return
	}

	if pickCanceled || (file == "" && browseRoot == "") {
		status, serr := s.remoteViewer.Connection.Status()
		if serr != nil {
			writeHTTPError(w, serr, false)
			return
		}
		writeJSON(w, http.StatusOK, status)
		return
	}

	if browseRoot != "" {
		if !strings.EqualFold(filepath.Ext(browseRel), ".toml") {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "remoteConfigurationInvalid"}, false)
			return
		}
		if online, oerr := s.checkPlatformOnlineOnly(r.Context(), filepath.Join(browseRoot, filepath.FromSlash(browseRel))); oerr != nil || online {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This selection is not available in the allowed folders."}, false)
			return
		}
		status, ierr := s.remoteViewer.Connection.ImportFromRoot(browseRoot, browseRel, generation)
		if ierr != nil {
			writeHTTPError(w, ierr, false)
			return
		}
		writeJSON(w, http.StatusOK, status)
		return
	}

	if !usedNative && !strings.EqualFold(filepath.Ext(file), ".toml") {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "remoteConfigurationInvalid"}, false)
		return
	}

	status, ierr := s.remoteViewer.Connection.Import(file, generation)
	if ierr != nil {
		writeHTTPError(w, ierr, false)
		return
	}
	writeJSON(w, http.StatusOK, status)
}

func (s *Server) handleViewerRemoteForget(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if _, herr := s.requireRemoteViewerBundle(r.Context(), r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var ignored struct{}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &ignored); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	s.remoteViewer.RevokeAll()
	if herr := s.remoteViewer.Connection.Forget(); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	writeJSON(w, http.StatusOK, viewer.RemoteStatus{})
}

func (s *Server) handleViewerRemoteOpen(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := requireViewerLoopback(r, info.listenPort); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.requireNetworkChoice("external"); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if _, herr := s.requireRemoteViewerBundle(r.Context(), r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	var body viewerRemoteOpenRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if strings.TrimSpace(body.RequestID) == "" ||
		strings.TrimSpace(body.ID) == "" ||
		strings.TrimSpace(body.Path) == "" ||
		strings.TrimSpace(body.Index) == "" ||
		strings.TrimSpace(body.Reference) == "" ||
		strings.TrimSpace(body.Locus) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Missing required remote viewer fields."}, false)
		return
	}

	session, herr := s.remoteViewer.Open(
		r.Context(),
		body.RequestID,
		body.ID,
		body.Path,
		body.Index,
		body.Reference,
		body.Locus,
		body.Confirmed,
	)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	writeJSON(w, http.StatusOK, session)
}

func (s *Server) handleViewerLocalData(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if herr := requireViewerLoopback(r, info.listenPort); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	// Validate the viewer session token purely in memory before touching settings on disk.
	if herr := s.viewerFiles.PrecheckRequest(r, r.URL.Path); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	lib, _, herr := s.resolveViewerLibraries(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.viewerFiles.Serve(w, r, r.URL.Path, lib.Roots, lib.Key); herr != nil {
		writeHTTPError(w, herr, false)
	}
}

func (s *Server) handleViewerCfastaSlice(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if herr := requireViewerLoopback(r, info.listenPort); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.viewerFiles.PrecheckCfastaRequest(r, r.URL.Path); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	lib, _, herr := s.resolveViewerLibraries(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.viewerFiles.ServeCfastaSlice(w, r, r.URL.Path, lib.Roots, lib.Key); herr != nil {
		writeHTTPError(w, herr, false)
	}
}

func (s *Server) handleViewerRemoteData(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if herr := s.requireNetworkChoice("external"); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := requireViewerLoopback(r, info.listenPort); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.remoteViewer.Serve(w, r, r.URL.Path); herr != nil {
		writeHTTPError(w, herr, false)
	}
}
