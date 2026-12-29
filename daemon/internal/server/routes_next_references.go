package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

const (
	referenceJobTimeout = 45 * time.Second
	ancestryFilename    = "wgsextract-ancestry-hgdp1kg-v1.npz"
)

var (
	ancestryLicences = []string{"gnomAD v3.1 HGDP+1KG (Koenig et al. 2024, Genome Research; CC0 1.0)"}

	refResourceNames = map[string]struct{}{
		"bootstrap": {}, "gene-map": {}, "dbsnp": {}, "cytobands": {},
		"microarray-targets": {}, "aadr": {}, "ancestry": {}, "ybrowse": {},
		"test-genome": {}, "vep": {}, "clinvar": {}, "revel": {}, "gnomad": {},
		"cadd": {}, "gerp": {}, "phylop": {}, "spliceai": {}, "alphamissense": {},
		"pharmgkb": {},
	}
	refPerBuildResources = map[string]struct{}{
		"dbsnp": {}, "cytobands": {}, "cadd": {}, "gerp": {}, "phylop": {},
	}
	refVEPChoices = map[string]struct{}{
		"species": {}, "assembly": {}, "vep_version": {}, "engine": {},
	}
	refBuilds = map[string]struct{}{
		"hg19": {}, "hg38": {},
	}
	refGnomadReleases = map[string]struct{}{
		"2.1.1": {}, "4.1": {},
	}
	refDownloadKinds = map[string]struct{}{
		"reference": {}, "example": {}, "example-tag": {}, "example-all": {},
		"resource": {}, "ancestry": {}, "analysis": {},
	}
	refLocalOnlyDownloadKinds = map[string]struct{}{
		"ancestry": {}, "analysis": {}, "resource": {}, "example-tag": {}, "example-all": {},
	}
	mountOctalEscapeRe = regexp.MustCompile(`\\([0-7]{3})`)
)

type refServerCaps struct {
	native                bool
	referenceRemoval      bool
	destructiveAllowed    bool
	guardedPublicDownload bool
	clientJobIDs          bool
}

// requireReferenceBackend transfers one lease to the caller on success only.
func (s *Server) requireReferenceBackend() (*workspaceLease, refServerCaps, *auth.HTTPError) {
	s.bundleMu.RLock()
	manifest := s.manifest
	s.bundleMu.RUnlock()
	if manifest != nil && manifest.ID != "wgs-extract" {
		return nil, refServerCaps{}, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found", Code: "not_found"}
	}
	owner, err := s.acquireWorkspace()
	if err != nil {
		return nil, refServerCaps{}, workspaceUnavailable()
	}
	ws := owner.mustSnapshot()
	if ws.nativeJobs != nil && s.preflight != nil && ws.upstream == nil {
		destructive := s.cfg.AllowDestructive
		s.restartStateMu.RLock()
		if s.activeDestructiveAllowed != nil {
			destructive = *s.activeDestructiveAllowed
		}
		s.restartStateMu.RUnlock()
		dlSupported := jobs.SupportsPublicDownload(s.preflight)
		return owner, refServerCaps{
			native:                true,
			referenceRemoval:      s.cfg.AllowReferenceRemoval || destructive,
			destructiveAllowed:    destructive,
			guardedPublicDownload: dlSupported,
			clientJobIDs:          true,
		}, nil
	}
	if ws.upstream == nil {
		owner.Release()
		return nil, refServerCaps{}, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "CLI runtime is unavailable", Code: "upstream_unavailable"}
	}
	destructive := false
	s.restartStateMu.RLock()
	if s.activeDestructiveAllowed != nil {
		destructive = *s.activeDestructiveAllowed
	}
	s.restartStateMu.RUnlock()
	refRemoval := s.cfg.AllowReferenceRemoval || destructive
	guardedDL := true
	clientIDs := true
	if jm := s.currentJobManager(); jm != nil {
		if addr := jm.ActiveAddress(); addr != nil {
			destructive = addr.DestructiveAllowed
			refRemoval = refRemoval || destructive
		}
	}
	return owner, refServerCaps{
		native:                false,
		referenceRemoval:      refRemoval,
		destructiveAllowed:    destructive,
		guardedPublicDownload: guardedDL,
		clientJobIDs:          clientIDs,
	}, nil
}

// startReferenceJob submits a job to either the native Go JobManager or the upstream job server.
func (s *Server) startReferenceJob(
	ctx context.Context,
	ws workspaceSnapshot,
	caps refServerCaps,
	jobID string,
	operation string,
	params map[string]any,
) (string, *auth.HTTPError) {
	select {
	case ws.admissionGate <- struct{}{}:
	case <-ctx.Done():
		return "", &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Request cancelled.", Code: "cancelled"}
	}
	defer func() { <-ws.admissionGate }()

	if !s.isCurrentWorkspace(ws.generation) {
		return "", &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}
	}

	if caps.native {
		mgr := ws.nativeJobs
		preflight := s.preflight
		wsLease, err := mgr.HoldWorkspace()
		if err != nil {
			return "", jobsErrToHTTPError(err)
		}
		leaseTransferred := false
		defer func() {
			if !leaseTransferred && wsLease != nil {
				wsLease.Release()
			}
		}()

		pctx := s.buildPreflightContextForWorkspace(ws, true)
		if netMode, ok := params["network"].(string); ok && netMode != "" {
			pctx.Network = netMode
		}
		if allowLarge, ok := params["allow_large_download"].(bool); ok {
			pctx.AllowLargeDownload = allowLarge
		}
		sub, err := preflight.PrepareSubmission(ctx, jobs.PrepareRequest{
			Op:      operation,
			Params:  params,
			Context: pctx,
		})
		if err != nil {
			return "", jobsErrToHTTPError(err)
		}
		if sub.Op == "" {
			sub.Op = operation
		}
		if sub.Kind == "" {
			sub.Kind = jobs.KindJob
		}
		if _, err := jobs.ValidateSubmissionAdmission(sub, pctx, false, ""); err != nil {
			return "", jobsErrToHTTPError(err)
		}
		id := jobID
		if id == "" {
			id = newUUIDv4()
		}
		leaseTransferred = true
		snap, err := mgr.Submit(jobs.SubmitRequest{
			ID:                 id,
			Op:                 sub.Op,
			Kind:               sub.Kind,
			Params:             sub.Params,
			WriteFolders:       sub.WriteFolders,
			HeldWorkspaceLease: wsLease,
		})
		if err != nil {
			return "", jobsErrToHTTPError(err)
		}
		return snap.ID(), nil
	}

	// Upstream mode: POST /v1/ops/<operation>.
	bodyBytes, err := json.Marshal(params)
	if err != nil {
		return "", &auth.HTTPError{Status: http.StatusInternalServerError, Message: err.Error()}
	}
	u := url.URL{
		Scheme: ws.upstream.Scheme,
		Host:   ws.upstream.Host,
		Path:   "/v1/ops/" + strings.TrimPrefix(operation, "/"),
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, u.String(), bytes.NewReader(bodyBytes))
	if err != nil {
		return "", &auth.HTTPError{Status: http.StatusInternalServerError, Message: err.Error()}
	}
	req.Header.Set("Authorization", "Bearer "+ws.upstreamToken)
	req.Header.Set("Content-Type", "application/json")
	if jobID != "" && caps.clientJobIDs {
		req.Header.Set("X-WGSE-Job-ID", jobID)
	}
	resp, err := s.upstreamClient.Do(req)
	if err != nil {
		return "", &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "CLI runtime is unavailable", Code: "upstream_unavailable"}
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 2<<20))
	if resp.StatusCode == http.StatusConflict {
		return "", &auth.HTTPError{Status: http.StatusConflict, Message: extractUpstreamErrorMessage(raw, resp.StatusCode), Code: "conflict"}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return "", &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: extractUpstreamErrorMessage(raw, resp.StatusCode), Code: "upstream_unavailable"}
	}
	var parsed struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(raw, &parsed); err != nil || parsed.ID == "" {
		return "", &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "The CLI did not accept the reference operation.", Code: "upstream_unavailable"}
	}
	return parsed.ID, nil
}

// runReferenceJob submits an offline reference operation, waits for completion (up to 45s),
// and returns result.details.
func (s *Server) runReferenceJob(
	ctx context.Context,
	ws workspaceSnapshot,
	caps refServerCaps,
	operation string,
	params map[string]any,
) (map[string]any, *auth.HTTPError) {
	offlineParams := make(map[string]any, len(params)+1)
	for k, v := range params {
		offlineParams[k] = v
	}
	offlineParams["network"] = "off"

	jobID, herr := s.startReferenceJob(ctx, ws, caps, "", operation, offlineParams)
	if herr != nil {
		return nil, herr
	}

	waitCtx, cancel := context.WithTimeout(ctx, referenceJobTimeout)
	defer cancel()

	var (
		status  string
		details map[string]any
		errMsg  string
		errKind string
	)

	if caps.native {
		snap, err := ws.nativeJobs.Wait(waitCtx, jobID, referenceJobTimeout)
		if err != nil || snap == nil {
			return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "The reference operation did not finish.", Code: "upstream_error"}
		}
		rec := snap.Record()
		status = string(rec.Status)
		if rec.Result != nil {
			if d, ok := rec.Result["details"].(map[string]any); ok {
				details = d
			}
		}
		if rec.Error != nil {
			errMsg = rec.Error.Message
			errKind = rec.Error.Kind
		}
	} else {
		relReader := s.acquireResultReader(ws.generation)
		defer relReader()
		_ = s.followUpstreamJobEvents(waitCtx, ws, jobID, nil)
		var jobObj map[string]any
		if rerr := s.readUpstreamJSONWithSnapshot(waitCtx, ws, "/v1/jobs/"+jobID, "", &jobObj); rerr != nil {
			return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "The reference operation did not finish.", Code: "upstream_error"}
		}
		status, _ = jobObj["status"].(string)
		if resMap, ok := jobObj["result"].(map[string]any); ok {
			if d, ok := resMap["details"].(map[string]any); ok {
				details = d
			}
		}
		if eMap, ok := jobObj["error"].(map[string]any); ok {
			errMsg, _ = eMap["message"].(string)
			errKind, _ = eMap["kind"].(string)
		}
	}

	if status != "succeeded" {
		if errMsg == "" {
			errMsg = "The reference operation did not finish."
		}
		httpStatus := http.StatusBadGateway
		if operation == "ref/remove" && errKind == "usage" {
			httpStatus = http.StatusConflict
		}
		return nil, &auth.HTTPError{Status: httpStatus, Message: errMsg, Code: "reference_failed"}
	}
	if details == nil {
		return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "The CLI did not report reference details.", Code: "upstream_error"}
	}
	return details, nil
}

func extractReferenceLibrary(status map[string]any) (string, bool, *auth.HTTPError) {
	lib, ok := status["referenceLibrary"].(map[string]any)
	if !ok {
		return "", false, &auth.HTTPError{Status: http.StatusBadGateway, Message: "The CLI did not report a reference library.", Code: "upstream_error"}
	}
	libPath, okPath := lib["path"].(string)
	libExists, okExists := lib["exists"].(bool)
	if !okPath || libPath == "" || !okExists {
		return "", false, &auth.HTTPError{Status: http.StatusBadGateway, Message: "The CLI did not report a reference library.", Code: "upstream_error"}
	}
	genomes, _ := status["referenceGenomeLibrary"].(map[string]any)
	genomesAvail, _ := genomes["available"].(bool)
	return libPath, libExists && genomesAvail, nil
}

// --- Reference folders helpers ---

type refFolderInfo struct {
	path    string
	ready   bool
	allowed bool
}

func parseRefFolder(v any) refFolderInfo {
	m, ok := v.(map[string]any)
	if !ok {
		return refFolderInfo{}
	}
	p, ok := m["path"].(string)
	if !ok || !filepath.IsAbs(p) {
		return refFolderInfo{}
	}
	exists, _ := m["exists"].(bool)
	avail, _ := m["available"].(bool)
	allowed, _ := m["allowed"].(bool)
	return refFolderInfo{
		path:    p,
		ready:   exists || avail,
		allowed: allowed,
	}
}

func refPathStrictlyWithin(child, parent string) bool {
	rel, err := filepath.Rel(parent, child)
	if err != nil {
		return false
	}
	return rel != "" && rel != "." && rel != ".." && !strings.HasPrefix(rel, ".."+string(os.PathSeparator)) && !filepath.IsAbs(rel)
}

func missingRefFolders(status map[string]any) []refFolderInfo {
	candidates := []refFolderInfo{
		parseRefFolder(status["referenceLibrary"]),
		parseRefFolder(status["referenceGenomeLibrary"]),
	}
	seen := make(map[string]struct{}, 2)
	var out []refFolderInfo
	for _, f := range candidates {
		if f.ready {
			continue
		}
		if _, dup := seen[f.path]; dup {
			continue
		}
		seen[f.path] = struct{}{}
		out = append(out, f)
	}
	return out
}

func resolvePathAllowingMissing(target string) (string, error) {
	abs, err := filepath.Abs(target)
	if err != nil {
		return "", err
	}
	var tail []string
	cur := abs
	for {
		resolved, err := filepath.EvalSymlinks(cur)
		if err == nil {
			for i := len(tail) - 1; i >= 0; i-- {
				resolved = filepath.Join(resolved, tail[i])
			}
			return resolved, nil
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			return "", err
		}
		tail = append(tail, filepath.Base(cur))
		cur = parent
	}
}

type refFolderTargets struct {
	root  *os.Root
	paths []string
}

func (targets *refFolderTargets) create() error {
	for _, target := range targets.paths {
		if err := targets.root.MkdirAll(target, 0o755); err != nil {
			return err
		}
	}
	return nil
}

func (s *Server) localRefFolderTargets(missing []refFolderInfo) *refFolderTargets {
	workspace := s.activeWorkspaceDir()
	if workspace == "" {
		workspace = s.activeBundleRoot()
	}
	if workspace == "" {
		return nil
	}
	root, err := filepath.EvalSymlinks(workspace)
	if err != nil {
		return nil
	}
	for _, item := range missing {
		if item.path == "" || !refPathStrictlyWithin(item.path, workspace) {
			return nil
		}
	}
	dir, err := os.OpenRoot(root)
	if err != nil {
		return nil
	}
	targets := &refFolderTargets{root: dir}
	for _, item := range missing {
		target, err := resolvePathAllowingMissing(item.path)
		if err != nil || target == "" || !refPathStrictlyWithin(target, root) {
			dir.Close()
			return nil
		}
		rel, err := filepath.Rel(root, target)
		if err != nil {
			dir.Close()
			return nil
		}
		if _, serr := dir.Stat(rel); !os.IsNotExist(serr) {
			dir.Close()
			return nil
		}
		targets.paths = append(targets.paths, rel)
	}
	return targets
}

func displayWorkspacePath(value, bundleRoot, usersWorkspace string) string {
	type cand struct {
		token string
		root  string
	}
	cands := []cand{{"{{bundleWorkspace}}", bundleRoot}}
	if usersWorkspace != "" {
		cands = append(cands, cand{"{{usersWorkspace}}", usersWorkspace})
	}
	normSlash := func(p string) string {
		return strings.TrimRight(filepath.ToSlash(filepath.Clean(p)), "/")
	}
	nv := normSlash(value)
	bestDepth := -1
	bestToken := ""
	bestRel := ""
	for _, c := range cands {
		if c.root == "" {
			continue
		}
		nr := normSlash(c.root)
		if nr == "" {
			continue
		}
		isWin := len(c.root) >= 2 && (c.root[1] == ':' || strings.HasPrefix(c.root, `\\`))
		cv, cr := nv, nr
		if isWin {
			cv, cr = strings.ToLower(nv), strings.ToLower(nr)
		}
		var rel string
		matched := false
		if cv == cr {
			matched = true
			rel = ""
		} else if strings.HasPrefix(cv, cr+"/") {
			matched = true
			rel = nv[len(nr)+1:]
		}
		if matched && len(nr) > bestDepth {
			bestDepth = len(nr)
			bestToken = c.token
			bestRel = rel
		}
	}
	if bestDepth < 0 {
		return value
	}
	if bestRel == "" {
		return bestToken
	}
	return bestToken + "/" + bestRel
}

func referenceDiskName(folderPath string) string {
	probe, err := filepath.EvalSymlinks(folderPath)
	if err != nil {
		return ""
	}
	st, err := os.Stat(probe)
	if err != nil || !st.IsDir() {
		return ""
	}
	if runtime.GOOS == "linux" {
		raw, err := os.ReadFile("/proc/self/mountinfo")
		if err != nil {
			return ""
		}
		var mounts []string
		for _, line := range strings.Split(string(raw), "\n") {
			fields := strings.Split(line, " ")
			if len(fields) < 5 {
				continue
			}
			mp := mountOctalEscapeRe.ReplaceAllStringFunc(fields[4], func(m string) string {
				if n, perr := strconv.ParseUint(m[1:], 8, 8); perr == nil {
					return string([]byte{byte(n)})
				}
				return m
			})
			if mp != "" && (mp == probe || refPathStrictlyWithin(probe, mp)) {
				mounts = append(mounts, mp)
			}
		}
		sort.Slice(mounts, func(i, j int) bool { return len(mounts[i]) > len(mounts[j]) })
		if len(mounts) > 0 {
			base := filepath.Base(mounts[0])
			if base != "" && base != "." {
				return base
			}
			return mounts[0]
		}
	}
	vol := filepath.VolumeName(probe)
	if vol != "" {
		return vol
	}
	return ""
}

func (s *Server) buildReferenceFoldersPayload(status map[string]any) referenceFoldersPayload {
	genomes := parseRefFolder(status["referenceGenomeLibrary"])
	missing := missingRefFolders(status)
	canCreate := false
	if len(missing) > 0 {
		if targets := s.localRefFolderTargets(missing); targets != nil {
			targets.root.Close()
			canCreate = true
		}
	}
	state := "unavailable"
	if len(missing) == 0 {
		state = "ready"
	} else if canCreate {
		state = "setup"
	}
	for _, item := range missing {
		if !item.allowed {
			canCreate = false
			break
		}
	}
	paths := make([]string, 0, len(missing))
	labels := make([]string, 0, len(missing))
	bundleRoot := s.activeBundleRoot()
	usersWS := s.activeWorkspaceDir()
	for _, item := range missing {
		if item.path != "" {
			paths = append(paths, item.path)
			labels = append(labels, displayWorkspacePath(item.path, bundleRoot, usersWS))
		}
	}
	out := referenceFoldersPayload{
		State:         state,
		CanCreate:     canCreate,
		Missing:       paths,
		MissingLabels: labels,
	}
	if genomes.ready {
		if disk := referenceDiskName(genomes.path); disk != "" {
			out.Disk = disk
		}
	}
	return out
}

// --- Route handlers ---

func (s *Server) handleNextReferences(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body nextReferencesRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	owner, caps, herr := s.requireReferenceBackend()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer owner.Release()
	local := auth.IsLocalDesktopRequest(r, info.listenPort) && info.desktopAuthenticated
	cfgLayers := s.effectiveConfigLayerPaths()

	snap, herr := s.refProbeCache.getOrProbeLayers(r.Context(), owner, cfgLayers, body.Force, func(ws workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
		status, serr := s.runReferenceJob(ws.ctx, ws, caps, "ref/status", map[string]any{"inventory_only": true})
		if serr != nil {
			return referenceProbeSnapshot{}, serr
		}
		libPath, libAvail, lerr := extractReferenceLibrary(status)
		if lerr != nil {
			return referenceProbeSnapshot{}, lerr
		}
		listParams := map[string]any{"catalog_only": true}
		if libAvail {
			listParams = map[string]any{"ref": libPath}
		}
		listing, rerr := s.runReferenceJob(ws.ctx, ws, caps, "ref/list", listParams)
		if rerr != nil {
			return referenceProbeSnapshot{}, rerr
		}
		statusJSON, err := json.Marshal(status)
		if err != nil {
			return referenceProbeSnapshot{}, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not encode reference status."}
		}
		listingJSON, err := json.Marshal(listing)
		if err != nil {
			return referenceProbeSnapshot{}, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not encode reference listing."}
		}
		return referenceProbeSnapshot{
			StatusJSON:  statusJSON,
			ListingJSON: listingJSON,
			LibAvail:    libAvail,
			Folders:     s.buildReferenceFoldersPayload(status),
			Paths:       extractReferenceWatchedPathsWithLayers(cfgLayers, statusJSON),
		}, nil
	})
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	writeJSON(w, http.StatusOK, nextReferencesResponse{
		Status:                 snap.StatusJSON,
		Listing:                snap.ListingJSON,
		RemovalAllowed:         local && snap.LibAvail && caps.referenceRemoval,
		ResourceRemovalAllowed: local && caps.destructiveAllowed,
		DownloadsAvailable:     caps.guardedPublicDownload,
		Folders:                snap.Folders,
	})
}

func (s *Server) handleNextReferencesFoldersCreate(w http.ResponseWriter, r *http.Request, _ requestAuthInfo) {
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	expectedRaw, okExp := body["expected"].([]any)
	if body["confirmed"] != true || !okExp || len(body) != 2 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Confirm creating the configured reference folders.", Code: "usage"}, false)
		return
	}
	owner, caps, herr := s.requireReferenceBackend()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	status, herr := s.runReferenceJob(r.Context(), ws, caps, "ref/status", map[string]any{"inventory_only": true})
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	missing := missingRefFolders(status)
	if len(missing) != len(expectedRaw) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The reference folder settings changed. Refresh and try again.", Code: "conflict"}, false)
		return
	}
	for i, item := range missing {
		if sExp, ok := expectedRaw[i].(string); !ok || sExp != item.path {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The reference folder settings changed. Refresh and try again.", Code: "conflict"}, false)
			return
		}
	}
	if len(missing) > 0 {
		allAllowed := true
		for _, item := range missing {
			if !item.allowed {
				allAllowed = false
				break
			}
		}
		targets := s.localRefFolderTargets(missing)
		if targets != nil {
			defer targets.root.Close()
		}
		if !allAllowed || targets == nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "Reference folders cannot be created in this workspace.", Code: "conflict"}, false)
			return
		}
		if err := targets.create(); err != nil {
			writeHTTPError(w, err, false)
			return
		}
	}
	s.invalidateReferencesCache()
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handleNextReferencesExamples(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var ignored map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &ignored); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	owner, caps, herr := s.requireReferenceBackend()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	local := auth.IsLocalDesktopRequest(r, info.listenPort) && info.desktopAuthenticated

	type res struct {
		data map[string]any
		err  *auth.HTTPError
	}
	exCh := make(chan res, 1)
	stCh := make(chan res, 1)
	go func() {
		d, e := s.runReferenceJob(r.Context(), ws, caps, "library/examples/list", nil)
		exCh <- res{d, e}
	}()
	go func() {
		d, e := s.runReferenceJob(r.Context(), ws, caps, "ref/status", map[string]any{"inventory_only": true})
		stCh <- res{d, e}
	}()
	exRes := <-exCh
	stRes := <-stCh
	if exRes.err != nil {
		writeHTTPError(w, exRes.err, false)
		return
	}
	if stRes.err != nil {
		writeHTTPError(w, stRes.err, false)
		return
	}
	payload := make(map[string]any, len(exRes.data)+3)
	for k, v := range exRes.data {
		payload[k] = v
	}
	payload["testGenome"] = stRes.data["testGenome"]
	payload["downloadsAvailable"] = caps.guardedPublicDownload
	payload["resourceRemovalAllowed"] = local && caps.destructiveAllowed
	writeJSON(w, http.StatusOK, payload)
}

func (s *Server) handleNextReferencesDownload(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	kind, _ := body["kind"].(string)
	_, hasOptions := body["options"]
	if _, localOnly := refLocalOnlyDownloadKinds[kind]; localOnly || (hasOptions && body["options"] != nil) {
		if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "These downloads are only available on this computer.", Code: "desktop_only"}, false)
			return
		}
	}

	// Validate reference download review request shape.
	for k := range body {
		switch k {
		case "kind", "id", "approval", "options":
		default:
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Select a catalog reference or public example.", Code: "usage"}, false)
			return
		}
	}
	id, okID := body["id"].(string)
	_, validKind := refDownloadKinds[kind]
	isAnalysis := kind == "analysis"
	validID := okID && ((isAnalysis && publicDownloadOpRe.MatchString(id)) || (!isAnalysis && publicDownloadIDRe.MatchString(id)))
	rawOpts, optsPresent := body["options"]
	var optsMap map[string]any
	validOpts := false
	if isAnalysis {
		optsMap, validOpts = rawOpts.(map[string]any)
		validOpts = validOpts && optsMap != nil
	} else if !optsPresent || rawOpts == nil {
		validOpts = true
	} else if kind != "ancestry" {
		optsMap, validOpts = rawOpts.(map[string]any)
		validOpts = validOpts && optsMap != nil
	}
	approvalStr := ""
	hasApproval := false
	if rawApp, exists := body["approval"]; exists && rawApp != nil {
		a, ok := rawApp.(string)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Select a catalog reference or public example.", Code: "usage"}, false)
			return
		}
		approvalStr = a
		hasApproval = true
	}
	if !validKind || !validID || !validOpts {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Select a catalog reference or public example.", Code: "usage"}, false)
		return
	}
	if kind == "resource" {
		useType, herr := s.activeUseType()
		if herr != nil {
			writeHTTPError(w, herr, false)
			return
		}
		if err := defaultDesktopPolicy.RequireAllowedUse(id, useType); err != nil && errors.Is(err, policy.ErrUseTypeDisallowed) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: err.Error(), Code: "use_type_disallowed"}, false)
			return
		}
	}

	owner, caps, herr := s.requireReferenceBackend()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	if !caps.guardedPublicDownload {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Downloads need a newer CLI.", Code: "upstream_unavailable"}, false)
		return
	}

	var ancestryFile string
	var ancestryInstalled bool
	if kind == "ancestry" {
		status, herr := s.runReferenceJob(r.Context(), ws, caps, "ref/status", map[string]any{"inventory_only": true})
		if herr != nil {
			writeHTTPError(w, herr, false)
			return
		}
		anc, ok := status["ancestry"].(map[string]any)
		f, okF := anc["file"].(string)
		inst, okInst := anc["installed"].(bool)
		if !ok || !okF || !okInst {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The CLI did not report the ancestry reference.", Code: "conflict"}, false)
			return
		}
		if id != "hgdp1kg-v1" || filepath.Base(f) != ancestryFilename {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "This CLI does not report the expected ancestry reference.", Code: "conflict"}, false)
			return
		}
		if inst {
			writeJSON(w, http.StatusOK, map[string]any{"installed": true})
			return
		}
		ancestryFile = f
		ancestryInstalled = inst
	}

	var approved downloadApproval
	var foundApproved bool
	if hasApproval {
		approved, foundApproved = s.refDownloadApprovals.take(approvalStr)
	}

	selector := map[string]any{"kind": kind, "id": id}
	if optsMap != nil {
		cleaned := make(map[string]any, len(optsMap))
		for k, v := range optsMap {
			if isAnalysis && (k == "network" || k == "download" || k == "allow_large_download") {
				continue
			}
			cleaned[k] = v
		}
		selector["options"] = cleaned
	}

	var (
		planKind      string
		planID        string
		origins       []string
		files         []string
		folders       []string
		downloadBytes any
		licences      []string
	)
	if kind == "ancestry" && !ancestryInstalled {
		planKind = "public-download"
		planID = ancestryFile
		files = []string{ancestryFilename}
		folders = []string{filepath.Dir(ancestryFile)}
		origins = []string{"https://github.com", "https://release-assets.githubusercontent.com"}
		downloadBytes = nil
		licences = ancestryLicences
	} else {
		planMap, perr := s.reviewPublicDownloadPlan(r.Context(), ws, caps, selector)
		if perr != nil {
			writeHTTPError(w, perr, false)
			return
		}
		planKind, _ = planMap["kind"].(string)
		planID, _ = planMap["plan"].(string)
		origins = extractStringList(planMap["origins"])
		files = extractStringList(planMap["files"])
		folders = extractStringList(planMap["folders"])
		licences = extractStringList(planMap["licences"])
		if db, ok := planMap["download_bytes"].(float64); ok && db > 0 {
			downloadBytes = db
		}
	}

	if planKind != "public-download" || planID == "" || (kind != "ancestry" && !publicDownloadPlanRe.MatchString(planID)) ||
		len(origins) == 0 || len(files) == 0 || len(folders) == 0 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Could not read the public download plan.", Code: "upstream_error"}, false)
		return
	}

	disclosure := map[string]any{
		"origins":       origins,
		"files":         files,
		"folders":       folders,
		"downloadBytes": downloadBytes,
	}
	if len(licences) > 0 {
		disclosure["licences"] = licences
	}

	originHeader := r.Header.Get("X-WGSE-Origin")
	var (
		respPayload map[string]any
		respErr     *auth.HTTPError
	)
	lockErr := s.withCurrentNetworkMode(func(mode string) error {
		if mode == "off" {
			c := cloneFlatMap(disclosure)
			c["mode"] = "blocked"
			respPayload = map[string]any{"consent": c}
			return nil
		}
		if hasApproval && foundApproved &&
			approved.generation == ws.generation &&
			approved.kind == kind &&
			approved.id == id &&
			approved.plan == planID &&
			approved.mode == mode &&
			approved.expires.After(s.refDownloadApprovals.now()) {
			if kind == "ancestry" {
				refDir := filepath.Dir(filepath.Dir(ancestryFile))
				jid, serr := s.startReferenceJob(r.Context(), ws, caps, approvalStr, "data/get", map[string]any{
					"dataset":              "ancestry",
					"ref":                  refDir,
					"network":              mode,
					"allow_large_download": mode == "low",
				})
				if serr != nil {
					if serr.Status == http.StatusConflict {
						respErr = serr
					} else {
						respPayload = map[string]any{"uncertain": true}
					}
					return nil
				}
				respPayload = map[string]any{"job": map[string]any{"id": jid}}
				return nil
			}
			launchBody := cloneFlatMap(selector)
			launchBody["plan"] = planID
			launchBody["network"] = mode
			launchBody["allow_large_download"] = mode == "low"
			orig := ""
			if isAnalysis {
				orig = originHeader
			}
			jid, lerr := s.launchPublicDownload(r.Context(), ws, caps, launchBody, approvalStr, orig)
			if lerr != nil {
				if lerr.Status < 500 && lerr.Code != "job_id_in_use" {
					respErr = lerr
					return nil
				}
				if s.checkJobExists(r.Context(), ws, caps, approvalStr) {
					respPayload = map[string]any{"job": map[string]any{"id": approvalStr}}
				} else {
					respPayload = map[string]any{"uncertain": true}
				}
				return nil
			}
			respPayload = map[string]any{"job": map[string]any{"id": jid}}
			return nil
		}
		ticket, terr := s.refDownloadApprovals.put(downloadApproval{
			generation: ws.generation,
			kind:       kind,
			id:         id,
			plan:       planID,
			mode:       mode,
			expires:    s.refDownloadApprovals.now().Add(downloadApprovalLifetime),
		})
		if terr != nil {
			respErr = &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not issue download approval."}
			return nil
		}
		c := cloneFlatMap(disclosure)
		c["mode"] = mode
		c["approval"] = ticket
		respPayload = map[string]any{"consent": c}
		return nil
	})
	if lockErr != nil {
		writeHTTPError(w, lockErr, false)
		return
	}
	if respErr != nil {
		writeHTTPError(w, respErr, false)
		return
	}
	if respPayload["job"] != nil || respPayload["uncertain"] != nil {
		s.invalidateReferencesCache()
	}
	writeJSON(w, http.StatusOK, respPayload)
}

func (s *Server) reviewPublicDownloadPlan(ctx context.Context, ws workspaceSnapshot, caps refServerCaps, selector map[string]any) (map[string]any, *auth.HTTPError) {
	if caps.native {
		pctx := s.buildPreflightContextForWorkspace(ws, true)
		pctx.Network = "off"
		pctx.AllowLargeDownload = false
		res, supported, err := jobs.PreparePublicDownload(ctx, s.preflight, selector, "", pctx)
		if !supported {
			return nil, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Downloads need a newer CLI.", Code: "upstream_unavailable"}
		}
		if err != nil {
			return nil, jobsErrToHTTPError(err)
		}
		return res.Plan, nil
	}
	return s.callUpstreamDownload(ctx, ws, selector, "", "")
}

func (s *Server) launchPublicDownload(ctx context.Context, ws workspaceSnapshot, caps refServerCaps, launchBody map[string]any, jobID, originHeader string) (string, *auth.HTTPError) {
	if caps.native {
		select {
		case ws.admissionGate <- struct{}{}:
		case <-ctx.Done():
			return "", &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Request cancelled.", Code: "cancelled"}
		}
		defer func() { <-ws.admissionGate }()
		if !s.isCurrentWorkspace(ws.generation) {
			return "", &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}
		}
		if err := ws.nativeJobs.CheckJobIDAvailable(jobID); err != nil {
			return "", jobsErrToHTTPError(err)
		}
		var origin *jobs.JobOrigin
		if kind, _ := launchBody["kind"].(string); kind == "analysis" {
			id, _ := launchBody["id"].(string)
			var oerr error
			origin, oerr = parseSubmittedOrigin(originHeader, true, id, nil)
			if oerr != nil {
				return "", jobsErrToHTTPError(oerr)
			}
		}
		wsLease, err := ws.nativeJobs.HoldWorkspace()
		if err != nil {
			return "", jobsErrToHTTPError(err)
		}
		leaseTransferred := false
		defer func() {
			if !leaseTransferred && wsLease != nil {
				wsLease.Release()
			}
		}()
		pctx := s.buildPreflightContextForWorkspace(ws, true)
		if nm, ok := launchBody["network"].(string); ok {
			pctx.Network = nm
		}
		if al, ok := launchBody["allow_large_download"].(bool); ok {
			pctx.AllowLargeDownload = al
		}
		res, supported, err := jobs.PreparePublicDownload(ctx, s.preflight, launchBody, jobID, pctx)
		if !supported {
			return "", &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Downloads need a newer CLI.", Code: "upstream_unavailable"}
		}
		if err != nil {
			return "", jobsErrToHTTPError(err)
		}
		if res.Submission == nil {
			return "", &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Preflight returned an empty submission."}
		}
		if _, err := jobs.ValidateSubmissionAdmission(res.Submission, pctx, false, ""); err != nil {
			return "", jobsErrToHTTPError(err)
		}
		subKind := res.Submission.Kind
		if subKind == "" {
			subKind = jobs.KindJob
		}
		leaseTransferred = true
		snap, err := ws.nativeJobs.Submit(jobs.SubmitRequest{
			ID:                   jobID,
			Op:                   res.Submission.Op,
			Kind:                 subKind,
			Params:               res.Submission.Params,
			WriteFolders:         res.Submission.WriteFolders,
			IsolatedOutdir:       res.Submission.IsolatedOutdir,
			ApprovedDownloadPlan: res.Submission.ApprovedDownloadPlan,
			Origin:               origin,
			HeldWorkspaceLease:   wsLease,
		})
		if err != nil {
			return "", jobsErrToHTTPError(err)
		}
		return snap.ID(), nil
	}
	resMap, herr := s.callUpstreamDownload(ctx, ws, launchBody, jobID, originHeader)
	if herr != nil {
		return "", herr
	}
	jid, _ := resMap["id"].(string)
	if jid != jobID {
		return "", &auth.HTTPError{Status: http.StatusBadGateway, Message: "Unexpected download job response."}
	}
	return jid, nil
}

func (s *Server) callUpstreamDownload(ctx context.Context, ws workspaceSnapshot, body map[string]any, jobID, origin string) (map[string]any, *auth.HTTPError) {
	encoded, err := json.Marshal(body)
	if err != nil {
		return nil, &auth.HTTPError{Status: http.StatusInternalServerError, Message: err.Error()}
	}
	pathname := "/v1/data/downloads"
	if body["kind"] == "reference" {
		pathname = "/v1/ref/downloads"
	}
	u := url.URL{Scheme: ws.upstream.Scheme, Host: ws.upstream.Host, Path: pathname}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, u.String(), bytes.NewReader(encoded))
	if err != nil {
		return nil, &auth.HTTPError{Status: http.StatusInternalServerError, Message: err.Error()}
	}
	req.Header.Set("Authorization", "Bearer "+ws.upstreamToken)
	req.Header.Set("Content-Type", "application/json")
	if jobID != "" {
		req.Header.Set("X-WGSE-Job-ID", jobID)
	}
	if origin != "" {
		req.Header.Set("X-WGSE-Origin", origin)
	}
	resp, err := s.upstreamClient.Do(req)
	if err != nil {
		return nil, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "CLI runtime is unavailable", Code: "upstream_unavailable"}
	}
	defer resp.Body.Close()
	raw, readErr := io.ReadAll(io.LimitReader(resp.Body, (2<<20)+1))
	var parsed map[string]any
	if readErr != nil || len(raw) > 2<<20 {
		return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Could not read the public download plan."}
	}
	decodeErr := json.Unmarshal(raw, &parsed)
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		code := ""
		if eMap, ok := parsed["error"].(map[string]any); ok {
			code, _ = eMap["code"].(string)
		}
		return nil, &auth.HTTPError{Status: resp.StatusCode, Message: extractUpstreamErrorMessage(raw, resp.StatusCode), Code: code}
	}
	if decodeErr != nil || parsed == nil {
		return nil, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Could not read the public download plan."}
	}
	return parsed, nil
}

func (s *Server) checkJobExists(ctx context.Context, ws workspaceSnapshot, caps refServerCaps, jobID string) bool {
	if caps.native {
		_, err := ws.nativeJobs.Get(jobID)
		return err == nil
	}
	checkCtx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	var obj map[string]any
	return s.readUpstreamJSONWithSnapshot(checkCtx, ws, "/v1/jobs/"+jobID, "", &obj) == nil
}

func validReferenceResourceChoices(resource, action string, choices map[string]any) bool {
	if resource == "vep" {
		for k := range choices {
			if _, ok := refVEPChoices[k]; !ok {
				return false
			}
		}
		return true
	}
	if resource == "gnomad" && action == "remove" {
		if len(choices) != 1 {
			return false
		}
		rel, ok := choices["release"].(string)
		if !ok {
			return false
		}
		_, valid := refGnomadReleases[rel]
		return valid
	}
	if resource == "gnomad" && action == "verify" {
		for k := range choices {
			if k != "build" && k != "release" {
				return false
			}
		}
		if b, exists := choices["build"]; exists {
			bs, ok := b.(string)
			if !ok {
				return false
			}
			if _, valid := refBuilds[bs]; !valid {
				return false
			}
		}
		rel, ok := choices["release"].(string)
		if !ok {
			return false
		}
		if _, valid := refGnomadReleases[rel]; !valid {
			return false
		}
		return rel != "4.1" || choices["build"] != "hg19"
	}
	for k := range choices {
		if k != "build" {
			return false
		}
	}
	if b, exists := choices["build"]; exists {
		bs, ok := b.(string)
		if !ok {
			return false
		}
		if _, valid := refBuilds[bs]; !valid && (resource != "dbsnp" || bs != "t2t") {
			return false
		}
	}
	_, isPerBuild := refPerBuildResources[resource]
	_, hasBuild := choices["build"]
	return !isPerBuild || hasBuild
}

func (s *Server) handleNextReferencesResource(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Reference operations are only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	for k := range body {
		switch k {
		case "resource", "action", "expected", "confirmed", "options":
		default:
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Select a reference resource and supported action.", Code: "usage"}, false)
			return
		}
	}
	resource, _ := body["resource"].(string)
	action, _ := body["action"].(string)
	_, validRes := refResourceNames[resource]
	choices := map[string]any{}
	if rawOpts, exists := body["options"]; exists {
		m, ok := rawOpts.(map[string]any)
		if !ok || m == nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Select a reference resource and supported action.", Code: "usage"}, false)
			return
		}
		choices = m
	}
	if !validRes || (action != "verify" && action != "remove") || (resource == "bootstrap" && action == "remove") ||
		!validReferenceResourceChoices(resource, action, choices) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Select a reference resource and supported action.", Code: "usage"}, false)
		return
	}
	expected, hasExpected := body["expected"].(string)
	if action == "remove" && (body["confirmed"] != true || !hasExpected) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Confirm removing the selected reference resource.", Code: "usage"}, false)
		return
	}

	owner, caps, herr := s.requireReferenceBackend()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	if action == "remove" && !caps.destructiveAllowed {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Resource removal is off on this server.", Code: "forbidden"}, false)
		return
	}

	status, herr := s.runReferenceJob(r.Context(), ws, caps, "ref/status", map[string]any{"inventory_only": true})
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	refLibMap, _ := status["referenceLibrary"].(map[string]any)
	rootPath, _ := refLibMap["path"].(string)
	operation := "data/check"
	if action == "remove" {
		operation = "data/remove"
	}
	params := map[string]any{}
	location := rootPath

	switch resource {
	case "test-genome":
		tgMap, _ := status["testGenome"].(map[string]any)
		tgPath, okP := tgMap["path"].(string)
		if !okP || tgPath == "" || tgMap["status"] == "unavailable" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The test genome location is unavailable.", Code: "conflict"}, false)
			return
		}
		location = tgPath
		operation = "library/examples/list"
		params["test_genome"] = true
		params["mygenomes_library"] = filepath.Dir(location)
		if action == "verify" {
			if !hasExpected || expected != location {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The test genome location changed. Refresh and check again.", Code: "conflict"}, false)
				return
			}
			checked, cerr := s.runReferenceJob(r.Context(), ws, caps, operation, params)
			if cerr != nil {
				writeHTTPError(w, cerr, false)
				return
			}
			s.invalidateReferencesCache()
			writeJSON(w, http.StatusOK, map[string]any{"checked": checked})
			return
		}
		operation = "library/examples/remove"
	case "vep":
		vepMap, _ := status["vepCache"].(map[string]any)
		vepPath, okP := vepMap["path"].(string)
		if !okP || vepPath == "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The VEP cache location is unavailable.", Code: "conflict"}, false)
			return
		}
		location = vepPath
		params["dataset"] = "vep"
		for k, v := range choices {
			params[k] = v
		}
		params["vep_cache"] = location
	default:
		if rootPath == "" || refLibMap["exists"] != true {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The reference data library is unavailable.", Code: "conflict"}, false)
			return
		}
		params["dataset"] = resource
		params["ref"] = rootPath
		if action == "verify" {
			if b, ok := choices["build"]; ok {
				params["build"] = b
			}
			if resource == "gnomad" {
				params["release"] = choices["release"]
			}
		} else {
			if _, perBuild := refPerBuildResources[resource]; perBuild {
				params["build"] = choices["build"]
			}
			if resource == "gnomad" {
				params["release"] = choices["release"]
			}
		}
	}

	if !hasExpected || expected != location {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The configured location changed. Refresh and try again.", Code: "conflict"}, false)
		return
	}
	params["network"] = "off"
	jid, serr := s.startReferenceJob(r.Context(), ws, caps, "", operation, params)
	if serr != nil {
		writeHTTPError(w, serr, false)
		return
	}
	s.invalidateReferencesCache()
	writeJSON(w, http.StatusOK, map[string]any{"job": map[string]any{"id": jid}})
}

func (s *Server) handleNextReferencesCheck(w http.ResponseWriter, r *http.Request, _ requestAuthInfo) {
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	for k := range body {
		if k != "action" && k != "file" && k != "aligner" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Select a local reference to check.", Code: "usage"}, false)
			return
		}
	}
	action, _ := body["action"].(string)
	file, okFile := body["file"].(string)
	aligner, hasAligner := body["aligner"]
	alignerStr := ""
	validAligner := true
	if hasAligner && aligner != nil {
		a, ok := aligner.(string)
		if !ok || action != "index" || (a != "bwa" && a != "bwa-mem2") {
			validAligner = false
		}
		alignerStr = a
	}
	if (action != "index" && action != "verify" && action != "count-ns") || !okFile || !validAligner {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Select a local reference to check.", Code: "usage"}, false)
		return
	}

	owner, caps, herr := s.requireReferenceBackend()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	status, herr := s.runReferenceJob(r.Context(), ws, caps, "ref/status", map[string]any{"inventory_only": true})
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	genomes, okGenomes := status["genomes"].([]any)
	rgl, okRGL := status["referenceGenomeLibrary"].(map[string]any)
	rglPath, okPath := rgl["path"].(string)
	rglAvail, _ := rgl["available"].(bool)
	found := false
	if okGenomes && okRGL && okPath && rglAvail && file != "" && file == filepath.Base(file) {
		for _, rawG := range genomes {
			gm, ok := rawG.(map[string]any)
			if ok && gm["name"] == file && gm["indexing"] != true {
				found = true
				break
			}
		}
	}
	if !found {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The reference is unavailable or already being indexed.", Code: "conflict"}, false)
		return
	}
	params := map[string]any{
		"ref":     filepath.Join(rglPath, file),
		"network": "off",
	}
	if alignerStr != "" {
		params["aligner"] = alignerStr
	}
	op := "ref/index"
	switch action {
	case "verify":
		op = "ref/check"
	case "count-ns":
		op = "ref/check"
		params["count_ns"] = true
	}
	jid, serr := s.startReferenceJob(r.Context(), ws, caps, "", op, params)
	if serr != nil {
		writeHTTPError(w, serr, false)
		return
	}
	s.invalidateReferencesCache()
	writeJSON(w, http.StatusOK, map[string]any{"job": map[string]any{"id": jid}})
}

func (s *Server) handleNextReferencesRemove(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Reference removal is only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	genome, okGenome := body["genome"].(string)
	library, okLib := body["library"].(string)
	expected, okExp := body["expected"].(string)
	if body["confirmed"] != true || !okGenome || genome == "" || !okLib || !okExp || !sha256HexRe.MatchString(expected) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Confirm which catalog reference to remove.", Code: "usage"}, false)
		return
	}

	owner, caps, herr := s.requireReferenceBackend()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	if !caps.referenceRemoval {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Reference removal is off on this server.", Code: "forbidden"}, false)
		return
	}
	status, herr := s.runReferenceJob(r.Context(), ws, caps, "ref/status", map[string]any{"inventory_only": true})
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	libPath, libAvail, herr := extractReferenceLibrary(status)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if !libAvail || library != libPath {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The active reference library is unavailable or has changed.", Code: "conflict"}, false)
		return
	}
	details, derr := s.runReferenceJob(r.Context(), ws, caps, "ref/remove", map[string]any{
		"genome":   genome,
		"ref":      libPath,
		"expected": expected,
	})
	if derr != nil {
		writeHTTPError(w, derr, false)
		return
	}
	s.invalidateReferencesCache()
	writeJSON(w, http.StatusOK, details)
}

func extractStringList(v any) []string {
	arr, ok := v.([]any)
	if !ok || len(arr) == 0 {
		return nil
	}
	out := make([]string, 0, len(arr))
	for _, item := range arr {
		s, ok := item.(string)
		if !ok {
			return nil
		}
		out = append(out, s)
	}
	return out
}

func cloneFlatMap(src map[string]any) map[string]any {
	out := make(map[string]any, len(src)+2)
	for k, v := range src {
		out[k] = v
	}
	return out
}
