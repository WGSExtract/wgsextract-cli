package server

import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

const (
	libraryScanPlanTTL     = 30 * time.Minute
	maxLibraryImportFiles  = 50_000
	libraryPlanSchema      = "wgsextract.mygenomes-plan/1"
	suggestTimeLimit       = 12 * time.Second
	maxCancelledSuggestIDs = 32
	maxDeepScanLineBytes   = 16 << 20 // 16 MiB
	maxSuggestStdoutBytes  = 1 << 20  // 1 MiB
)

var (
	libraryScanIDRe     = regexp.MustCompile(`^[a-f0-9]{32}$`)
	suggestUUIDv4Re     = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)
	libraryVersionHexRe = regexp.MustCompile(`^[a-f0-9]{64}$`)
	allowedScanLayouts  = map[string]struct{}{
		"auto":                  {},
		"person-folders":        {},
		"flat":                  {},
		"single-person":         {},
		"single-tester":         {},
		"multi-tester":          {},
		"subfolders-per-tester": {},
	}
	allowedScanOrigins = map[string]struct{}{
		"auto":                         {},
		"all-lab":                      {},
		"all-generated":                {},
		"top-lab-subfolders-generated": {},
		"mixed":                        {},
	}
	allowedScanDepths    = map[string]struct{}{"quick": {}, "deep": {}}
	allowedSuggestStatus = map[string]struct{}{"match": {}, "ambiguous": {}, "no_match": {}, "insufficient_data": {}}
	allowedSuggestReason = map[string]struct{}{"unsupported_format": {}, "panel_unavailable": {}, "size_limit": {}, "time_limit": {}, "cancelled": {}}
)

type retainedQuickScan struct {
	id         string
	generation uint64
	version    string
	plan       *jobs.LibraryScanPlan
	progress   jobs.LibraryScanProgress
	expiresAt  time.Time
}

type activeDeepScan struct {
	id         string
	generation uint64
	version    string
	state      string // running | done | cancelled | failed
	plan       *jobs.LibraryScanPlan
	progress   jobs.LibraryScanProgress
	errPayload *ErrorDetail
	expiresAt  time.Time
	cancelCh   chan struct{}
	cancelOnce sync.Once
	doneCh     chan struct{}
}

func (d *activeDeepScan) triggerCancel() {
	d.cancelOnce.Do(func() {
		close(d.cancelCh)
	})
}

func (d *activeDeepScan) isCancelled() bool {
	select {
	case <-d.cancelCh:
		return true
	default:
		return false
	}
}

func (d *activeDeepScan) viewLocked() *LibraryDeepScan {
	shown := &LibraryDeepScan{
		ScanID:   d.id,
		State:    d.state,
		Progress: d.progress,
		Error:    d.errPayload,
	}
	if d.plan != nil {
		shown.Plan = &d.plan.LibraryScanResult
	}
	return shown
}

func quickScanResponse(id string, plan *jobs.LibraryScanPlan) *LibraryQuickScan {
	return &LibraryQuickScan{
		ScanID:       id,
		Schema:       plan.Schema,
		Scanned:      plan.Scanned,
		Layout:       plan.Layout,
		OriginMode:   plan.OriginMode,
		Depth:        plan.Depth,
		Entries:      plan.Entries,
		Singlets:     plan.Singlets,
		Limited:      plan.Limited,
		SkippedLinks: plan.SkippedLinks,
	}
}

func newScanHexID() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

// libraryScanStore manages active and completed deep library folder scans.
type libraryScanStore struct {
	mu       sync.Mutex
	quick    *retainedQuickScan
	deep     *activeDeepScan
	closing  bool
	now      func() time.Time
	activeWg sync.WaitGroup
}

func newLibraryScanStore() *libraryScanStore {
	return &libraryScanStore{now: time.Now}
}

func (st *libraryScanStore) expireLocked() {
	now := st.now()
	if st.quick != nil && !now.Before(st.quick.expiresAt) {
		st.quick = nil
	}
	if st.deep != nil && !st.deep.expiresAt.IsZero() && !now.Before(st.deep.expiresAt) {
		st.deep = nil
	}
}

func (st *libraryScanStore) RetainQuick(generation uint64, plan *jobs.LibraryScanPlan, progress jobs.LibraryScanProgress, version string) (*LibraryQuickScan, *auth.HTTPError) {
	st.mu.Lock()
	defer st.mu.Unlock()
	if st.closing {
		return nil, &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "stopping", Message: "The server is stopping."}
	}
	st.expireLocked()
	q := &retainedQuickScan{
		id:         newScanHexID(),
		generation: generation,
		version:    version,
		plan:       plan,
		progress:   progress,
		expiresAt:  st.now().Add(libraryScanPlanTTL),
	}
	st.quick = q
	return quickScanResponse(q.id, plan), nil
}

type deepScanRunner func(ctx context.Context, cancelCh <-chan struct{}, onProgress func(jobs.LibraryScanProgress)) (plan *jobs.LibraryScanPlan, progress *jobs.LibraryScanProgress, cancelled bool, errPayload *ErrorDetail)

// Retain before publishing the scan. A superseded scan can exit before
// invoking run, so only the scheduling goroutine can guarantee cleanup.
func (st *libraryScanStore) StartDeep(owner *workspaceLease, version string, run deepScanRunner) (*LibraryDeepScan, *auth.HTTPError) {
	producer, err := owner.Retain()
	if err != nil {
		return nil, workspaceUnavailable()
	}
	ws := producer.mustSnapshot()
	st.mu.Lock()
	if st.closing {
		st.mu.Unlock()
		producer.Release()
		return nil, &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "stopping", Message: "The server is stopping."}
	}
	st.expireLocked()
	var prevDone <-chan struct{}
	if st.deep != nil {
		st.deep.triggerCancel()
		prevDone = st.deep.doneCh
	}
	scan := &activeDeepScan{
		id:         newScanHexID(),
		generation: ws.generation,
		version:    version,
		state:      "running",
		cancelCh:   make(chan struct{}),
		doneCh:     make(chan struct{}),
	}
	st.deep = scan
	view := scan.viewLocked()
	st.activeWg.Add(1)
	st.mu.Unlock()

	go func() {
		defer st.activeWg.Done()
		defer close(scan.doneCh)
		defer producer.Release()
		if prevDone != nil {
			<-prevDone
		}
		if scan.isCancelled() || ws.ctx.Err() != nil {
			st.mu.Lock()
			scan.state = "cancelled"
			st.mu.Unlock()
			return
		}
		plan, progress, cancelled, errPayload := run(ws.ctx, scan.cancelCh, func(p jobs.LibraryScanProgress) {
			st.mu.Lock()
			scan.progress = p
			st.mu.Unlock()
		})
		st.mu.Lock()
		if progress != nil {
			scan.progress = *progress
		}
		switch {
		case cancelled || scan.isCancelled():
			scan.state = "cancelled"
			scan.plan = nil
		case errPayload != nil:
			scan.state = "failed"
			scan.errPayload = errPayload
		default:
			scan.state = "done"
			scan.plan = plan
			scan.expiresAt = st.now().Add(libraryScanPlanTTL)
		}
		st.mu.Unlock()
	}()

	return view, nil
}

func (st *libraryScanStore) Status(generation uint64, scanID string) (*LibraryDeepScan, *auth.HTTPError) {
	st.mu.Lock()
	defer st.mu.Unlock()
	st.expireLocked()
	if st.deep == nil || st.deep.id != scanID || st.deep.generation != generation {
		return nil, &auth.HTTPError{Status: http.StatusNotFound, Code: "not_found", Message: "That folder scan is no longer available."}
	}
	return st.deep.viewLocked(), nil
}

func (st *libraryScanStore) Cancel(generation uint64, scanID string) (*LibraryDeepScan, *auth.HTTPError) {
	st.mu.Lock()
	defer st.mu.Unlock()
	st.expireLocked()
	if st.quick != nil && st.quick.id == scanID && st.quick.generation == generation {
		prog := st.quick.progress
		st.quick = nil
		return &LibraryDeepScan{ScanID: scanID, State: "cancelled", Progress: prog}, nil
	}
	if st.deep == nil || st.deep.id != scanID || st.deep.generation != generation {
		return nil, &auth.HTTPError{Status: http.StatusNotFound, Code: "not_found", Message: "That folder scan is no longer available."}
	}
	st.deep.triggerCancel()
	if st.deep.state == "done" {
		st.deep.state = "cancelled"
		st.deep.plan = nil
	}
	return st.deep.viewLocked(), nil
}

func (st *libraryScanStore) Plan(generation uint64, scanID string) (string, *jobs.LibraryScanPlan, *auth.HTTPError) {
	st.mu.Lock()
	defer st.mu.Unlock()
	st.expireLocked()
	if st.quick != nil && st.quick.id == scanID && st.quick.generation == generation {
		return st.quick.version, st.quick.plan, nil
	}
	if st.deep == nil || st.deep.id != scanID || st.deep.generation != generation {
		return "", nil, &auth.HTTPError{Status: http.StatusNotFound, Code: "not_found", Message: "That folder scan is no longer available."}
	}
	if st.deep.state != "done" || st.deep.plan == nil {
		return "", nil, &auth.HTTPError{Status: http.StatusConflict, Code: "conflict", Message: "That folder scan has no plan to import."}
	}
	return st.deep.version, st.deep.plan, nil
}

func (st *libraryScanStore) Release(generation uint64, scanID string) {
	st.mu.Lock()
	defer st.mu.Unlock()
	st.expireLocked()
	if st.quick != nil && st.quick.id == scanID && st.quick.generation == generation {
		st.quick = nil
	} else if st.deep != nil && st.deep.id == scanID && st.deep.generation == generation {
		st.deep = nil
	}
}

func (st *libraryScanStore) InvalidateWorkspace() {
	st.mu.Lock()
	st.quick = nil
	if st.deep != nil {
		st.deep.triggerCancel()
		st.deep = nil
	}
	st.mu.Unlock()
}

func (st *libraryScanStore) Close() {
	st.mu.Lock()
	st.closing = true
	st.quick = nil
	if st.deep != nil {
		st.deep.triggerCancel()
	}
	st.mu.Unlock()
	st.activeWg.Wait()
}

// comparisonSlot serializes one active library genotype-suggestion comparison with cancellation.
type comparisonSlot struct {
	mu        sync.Mutex
	activeID  string
	cancelFn  context.CancelFunc
	cancelled []string
	closing   bool
	timeLimit time.Duration
}

func newComparisonSlot() *comparisonSlot {
	return &comparisonSlot{timeLimit: suggestTimeLimit}
}

func interruptedSuggestion(reason string) map[string]any {
	return map[string]any{
		"status":     "insufficient_data",
		"reason":     reason,
		"incomplete": true,
		"compared":   0,
		"matches":    []any{},
	}
}

func (cs *comparisonSlot) isCancelledLocked(id string) bool {
	for _, cid := range cs.cancelled {
		if cid == id {
			return true
		}
	}
	return false
}

func (cs *comparisonSlot) Cancel(id string) {
	cs.mu.Lock()
	defer cs.mu.Unlock()
	if !cs.isCancelledLocked(id) {
		if len(cs.cancelled) >= maxCancelledSuggestIDs {
			cs.cancelled = cs.cancelled[1:]
		}
		cs.cancelled = append(cs.cancelled, id)
	}
	if cs.activeID == id && cs.cancelFn != nil {
		cs.cancelFn()
	}
}

func (cs *comparisonSlot) Close() {
	cs.mu.Lock()
	cs.closing = true
	if cs.cancelFn != nil {
		cs.cancelFn()
	}
	cs.mu.Unlock()
}

func (cs *comparisonSlot) Run(ctx context.Context, pyExec string, payload []byte, comparisonID string) (map[string]any, *auth.HTTPError) {
	return cs.RunWithRuntime(ctx, pyExec, nil, "", payload, comparisonID)
}

func (cs *comparisonSlot) RunWithRuntime(ctx context.Context, pyExec string, env []string, cwd string, payload []byte, comparisonID string) (map[string]any, *auth.HTTPError) {
	return cs.RunPreparedWithRuntime(ctx, pyExec, env, cwd, comparisonID, func(context.Context) ([]byte, *auth.HTTPError) {
		return payload, nil
	})
}

func (cs *comparisonSlot) RunPreparedWithRuntime(
	ctx context.Context,
	pyExec string,
	env []string,
	cwd string,
	comparisonID string,
	prepare func(context.Context) ([]byte, *auth.HTTPError),
) (map[string]any, *auth.HTTPError) {
	cs.mu.Lock()
	if cs.closing {
		cs.mu.Unlock()
		return nil, &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "stopping", Message: "The server is stopping."}
	}
	if cs.isCancelledLocked(comparisonID) {
		cs.mu.Unlock()
		return interruptedSuggestion("cancelled"), nil
	}
	if cs.activeID != "" {
		cs.mu.Unlock()
		return nil, &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "busy", Message: "A library comparison is already running."}
	}
	runCtx, cancel := context.WithTimeout(ctx, cs.timeLimit)
	cs.activeID = comparisonID
	cs.cancelFn = cancel
	cs.mu.Unlock()

	defer func() {
		cancel()
		cs.mu.Lock()
		if cs.activeID == comparisonID {
			cs.activeID = ""
			cs.cancelFn = nil
		}
		cs.mu.Unlock()
	}()

	if err := runCtx.Err(); err != nil {
		if errors.Is(err, context.DeadlineExceeded) {
			return interruptedSuggestion("time_limit"), nil
		}
		return interruptedSuggestion("cancelled"), nil
	}

	payload, prepErr := prepare(runCtx)
	cs.mu.Lock()
	wasCancelled := cs.isCancelledLocked(comparisonID)
	cs.mu.Unlock()
	if wasCancelled {
		return interruptedSuggestion("cancelled"), nil
	}
	if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
		return interruptedSuggestion("time_limit"), nil
	}
	if errors.Is(runCtx.Err(), context.Canceled) {
		return interruptedSuggestion("cancelled"), nil
	}
	if prepErr != nil {
		return nil, prepErr
	}

	res, startErr := jobs.RunHardenedPython(runCtx, jobs.PythonRunOptions{
		Executable:     pyExec,
		Args:           []string{"-m", "wgsextract_cli.server.library_suggest"},
		Cwd:            cwd,
		Env:            env,
		Stdin:          payload,
		MaxStdoutBytes: maxSuggestStdoutBytes,
		MaxStderrBytes: 64 << 10,
	})

	cs.mu.Lock()
	wasCancelled = cs.isCancelledLocked(comparisonID)
	cs.mu.Unlock()
	if wasCancelled {
		return interruptedSuggestion("cancelled"), nil
	}
	if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
		return interruptedSuggestion("time_limit"), nil
	}
	if errors.Is(runCtx.Err(), context.Canceled) {
		return interruptedSuggestion("cancelled"), nil
	}
	if startErr != nil || res == nil || res.WaitErr != nil || res.TerminateErr != nil || res.StdoutTruncated {
		return nil, &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "comparison_unavailable", Message: "The comparison did not finish."}
	}
	return validateSuggestReport(res.Stdout)
}

func validateSuggestReport(raw []byte) (map[string]any, *auth.HTTPError) {
	unavail := &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "comparison_unavailable", Message: "The comparison did not finish."}
	var report map[string]any
	if err := json.Unmarshal(raw, &report); err != nil || report == nil {
		return nil, unavail
	}
	if rawErr, hasErr := report["error"]; hasErr {
		arr, ok := rawErr.([]any)
		if !ok || len(arr) != 3 {
			return nil, unavail
		}
		statusF, ok1 := arr[0].(float64)
		codeStr, ok2 := arr[1].(string)
		msgStr, ok3 := arr[2].(string)
		statusInt := int(statusF)
		if !ok1 || !ok2 || !ok3 || float64(statusInt) != statusF || statusInt < 400 || statusInt > 599 || codeStr == "" {
			return nil, unavail
		}
		return nil, &auth.HTTPError{Status: statusInt, Code: codeStr, Message: msgStr}
	}
	if len(report) != 5 {
		return nil, unavail
	}
	statusStr, ok := report["status"].(string)
	if !ok {
		return nil, unavail
	}
	if _, valid := allowedSuggestStatus[statusStr]; !valid {
		return nil, unavail
	}
	if reasonVal := report["reason"]; reasonVal != nil {
		reasonStr, ok := reasonVal.(string)
		if !ok {
			return nil, unavail
		}
		if _, valid := allowedSuggestReason[reasonStr]; !valid {
			return nil, unavail
		}
	}
	comparedF, ok := report["compared"].(float64)
	if !ok || comparedF < 0 || math.Trunc(comparedF) != comparedF {
		return nil, unavail
	}
	if _, ok := report["incomplete"].(bool); !ok {
		return nil, unavail
	}
	matches, ok := report["matches"].([]any)
	if !ok {
		return nil, unavail
	}
	for _, item := range matches {
		m, ok := item.(map[string]any)
		if !ok || len(m) != 6 {
			return nil, unavail
		}
		if _, ok := m["person_id"].(string); !ok {
			return nil, unavail
		}
		if conf, ok := m["confidence"].(string); !ok || conf != "strong_similarity" {
			return nil, unavail
		}
		for _, intField := range []string{"shared_sites", "chromosomes", "opposing_genotypes"} {
			v, ok := m[intField].(float64)
			if !ok || math.Trunc(v) != v {
				return nil, unavail
			}
		}
		rel, ok := m["relatedness"].(float64)
		if !ok || math.IsNaN(rel) || math.IsInf(rel, 0) {
			return nil, unavail
		}
	}
	return report, nil
}

func combinedLibraryScanRoots(lib *library.Service) []string {
	seen := make(map[string]struct{})
	var out []string
	for _, list := range [][]string{lib.AllowedRoots(), lib.BrowseRoots()} {
		for _, r := range list {
			if r == "" {
				continue
			}
			if _, dup := seen[r]; dup {
				continue
			}
			seen[r] = struct{}{}
			out = append(out, r)
		}
	}
	if out == nil {
		out = []string{}
	}
	return out
}

func (s *Server) readRegistryOriginsForScan(ctx context.Context, lib *library.Service) (map[string]string, *auth.HTTPError) {
	regPath := lib.RegistryPath()
	if strings.TrimSpace(regPath) == "" {
		return nil, nil
	}
	isOnline := s.cfg.IsOnlineOnlyPath
	if isOnline == nil {
		isOnline = dataless.IsOnlineOnlyPath
	}
	res := library.ReadRegistryFile(ctx, regPath, isOnline)
	switch res.Status {
	case library.RegistryAbsent:
		return nil, nil
	case library.RegistryOK:
		if res.File == nil || len(res.File.Origins) == 0 {
			return nil, nil
		}
		marks := make(map[string]string, len(res.File.Origins))
		for k, v := range res.File.Origins {
			marks[k] = string(v)
		}
		return marks, nil
	default:
		return nil, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "conflict",
			Message: "The library's origin marks couldn't be read.",
		}
	}
}

func (s *Server) handleNativeLibraryScan(w http.ResponseWriter, r *http.Request, owner *workspaceLease, lib *library.Service) {
	ws := owner.mustSnapshot()
	if r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Folder scans do not accept query parameters."}, true)
		return
	}
	mgRoot := lib.MyGenomesRoot()
	if strings.TrimSpace(mgRoot) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "My Genomes library is not configured on this server."}, true)
		return
	}
	raw, herr := s.readBoundedJSONBody(r)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	body, herr := parseJSONObjectPreserveNumbers(raw)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	for k := range body {
		switch k {
		case "path", "layout", "origin_mode", "depth":
		default:
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected a JSON object with a folder path."}, true)
			return
		}
	}
	rawPath, okPath := body["path"].(string)
	if !okPath || strings.TrimSpace(rawPath) == "" || strings.ContainsRune(rawPath, 0) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Choose a local folder to scan."}, true)
		return
	}
	layout := "auto"
	if v, has := body["layout"]; has {
		str, ok := v.(string)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Unsupported layout."}, true)
			return
		}
		layout = str
	}
	if _, ok := allowedScanLayouts[layout]; !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: fmt.Sprintf("Unsupported layout: %q.", layout)}, true)
		return
	}
	originMode := "auto"
	if v, has := body["origin_mode"]; has {
		str, ok := v.(string)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Unsupported origin mode."}, true)
			return
		}
		originMode = str
	}
	if _, ok := allowedScanOrigins[originMode]; !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: fmt.Sprintf("Unsupported origin mode: %q.", originMode)}, true)
		return
	}
	depth := "quick"
	if v, has := body["depth"]; has {
		str, ok := v.(string)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Unsupported scan depth."}, true)
			return
		}
		depth = str
	}
	if _, ok := allowedScanDepths[depth]; !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: fmt.Sprintf("Unsupported scan depth: %q.", depth)}, true)
		return
	}

	callCtx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	marks, mherr := s.readRegistryOriginsForScan(callCtx, lib)
	if mherr != nil {
		writeHTTPError(w, mherr, true)
		return
	}
	var jobEpoch uint64
	if ws.nativeJobs != nil {
		jobEpoch = ws.nativeJobs.FinishedGeneration()
	}
	snap, serr := lib.Snapshot(callCtx, library.SnapshotOptions{JobEpoch: jobEpoch})
	if serr != nil || snap == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Code: "internal", Message: "Could not read current library version."}, true)
		return
	}
	version := snap.Version
	scanRoots := combinedLibraryScanRoots(lib)
	pctx := s.buildPreflightContextForWorkspace(ws, true)
	scanReq := jobs.LibraryScanRequest{
		Path:            rawPath,
		Layout:          layout,
		OriginMode:      originMode,
		Depth:           depth,
		MyGenomesRoot:   mgRoot,
		ScanRoots:       scanRoots,
		RegistryOrigins: marks,
		Context:         pctx,
	}

	if depth == "quick" {
		res, supported, err := jobs.RunLibraryScanQuick(callCtx, s.preflight, scanReq)
		if !supported {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "upstream_unavailable", Message: "Library scan helper is unavailable."}, true)
			return
		}
		if !s.isCurrentWorkspace(ws.generation) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Code: "workspace_changed", Message: "The job server changed. Refresh and try again."}, true)
			return
		}
		if err != nil {
			if writeFolderScanDiagnostic(w, err) {
				return
			}
			writeJobsError(w, err, true)
			return
		}
		out, rherr := s.libraryScans.RetainQuick(ws.generation, res.Plan, res.Progress, version)
		if rherr != nil {
			writeHTTPError(w, rherr, true)
			return
		}
		w.Header().Set("Cache-Control", "no-store")
		writeJSON(w, http.StatusOK, out)
		return
	}

	// Deep scan: validate path/roots/catalog synchronously before returning 202.
	supported, verr := jobs.RunLibraryScanValidate(callCtx, s.preflight, scanReq)
	if !supported {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "upstream_unavailable", Message: "Library scan helper is unavailable."}, true)
		return
	}
	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Code: "workspace_changed", Message: "The job server changed. Refresh and try again."}, true)
		return
	}
	if verr != nil {
		if writeFolderScanDiagnostic(w, verr) {
			return
		}
		writeJobsError(w, verr, true)
		return
	}

	pyEval := jobs.UnwrapPythonPreflight(s.preflight)
	if pyEval == nil {
		// In unit tests with a fake LibraryScanEvaluator (no real Python), run synchronously in background via LibraryScanQuick.
		view, sherr := s.libraryScans.StartDeep(owner, version, func(parent context.Context, cancelCh <-chan struct{}, _ func(jobs.LibraryScanProgress)) (*jobs.LibraryScanPlan, *jobs.LibraryScanProgress, bool, *ErrorDetail) {
			runCtx, cancel := context.WithCancel(parent)
			watcherDone := make(chan struct{})
			defer func() { cancel(); <-watcherDone }()
			go func() {
				defer close(watcherDone)
				select {
				case <-cancelCh:
					cancel()
				case <-runCtx.Done():
				}
			}()
			res, _, err := jobs.RunLibraryScanQuick(runCtx, s.preflight, scanReq)
			if err != nil {
				if runCtx.Err() != nil {
					return nil, nil, true, nil
				}
				var reqErr *jobs.RequestError
				if errors.As(err, &reqErr) && reqErr != nil {
					return nil, nil, false, &ErrorDetail{Code: reqErr.Code, Message: reqErr.Message}
				}
				return nil, nil, false, &ErrorDetail{Code: "internal", Message: "The scan failed."}
			}
			return res.Plan, &res.Progress, false, nil
		})
		if sherr != nil {
			writeHTTPError(w, sherr, true)
			return
		}
		w.Header().Set("Cache-Control", "no-store")
		writeJSON(w, http.StatusAccepted, view)
		return
	}

	pyExec, pyEnv, pyCwd, runtimeErr := pyEval.ResolvePythonRuntime()
	if runtimeErr != nil {
		writeJobsError(w, runtimeErr, true)
		return
	}
	view, sherr := s.libraryScans.StartDeep(owner, version, func(parent context.Context, cancelCh <-chan struct{}, onProgress func(jobs.LibraryScanProgress)) (*jobs.LibraryScanPlan, *jobs.LibraryScanProgress, bool, *ErrorDetail) {
		return runDeepScanSubprocessWithRuntime(parent, pyExec, pyEnv, pyCwd, scanReq, cancelCh, onProgress)
	})
	if sherr != nil {
		writeHTTPError(w, sherr, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusAccepted, view)
}

func runDeepScanSubprocess(
	parentCtx context.Context,
	pyExec string,
	scanReq jobs.LibraryScanRequest,
	cancelCh <-chan struct{},
	onProgress func(jobs.LibraryScanProgress),
) (*jobs.LibraryScanPlan, *jobs.LibraryScanProgress, bool, *ErrorDetail) {
	return runDeepScanSubprocessWithRuntime(parentCtx, pyExec, nil, "", scanReq, cancelCh, onProgress)
}

func runDeepScanSubprocessWithRuntime(
	parentCtx context.Context,
	pyExec string,
	pyEnv []string,
	pyCwd string,
	scanReq jobs.LibraryScanRequest,
	cancelCh <-chan struct{},
	onProgress func(jobs.LibraryScanProgress),
) (*jobs.LibraryScanPlan, *jobs.LibraryScanProgress, bool, *ErrorDetail) {
	if parentCtx == nil {
		parentCtx = context.Background()
	}
	ctx, cancel := context.WithCancel(parentCtx)
	defer cancel()

	encoded, merr := json.Marshal(scanReq)
	if merr != nil {
		return nil, nil, false, &ErrorDetail{Code: "internal", Message: "Could not encode scan request."}
	}
	encoded = append(encoded, '\n')

	proc, err := jobs.StartHardenedPython(ctx, jobs.PythonLaunchOptions{
		Executable:    pyExec,
		Args:          []string{"-m", jobs.PlanHelperModule, "--stream-scan"},
		Cwd:           pyCwd,
		Env:           pyEnv,
		StdinPipe:     true,
		CaptureStdout: true,
	})
	if err != nil {
		if parentCtx.Err() != nil {
			return nil, nil, true, nil
		}
		return nil, nil, false, &ErrorDetail{Code: "internal", Message: "Could not start the scan."}
	}
	stdin := proc.Stdin()
	stdout := proc.Stdout()

	var (
		closeStdinOnce  sync.Once
		cancelReqOnce   sync.Once
		cancelReqCh     = make(chan struct{})
		stopStdinCh     = make(chan struct{})
		stdinWriterDone = make(chan struct{})
		stopCancelWatch = make(chan struct{})
		cancelWatchDone = make(chan struct{})
	)
	interruptAndCloseStdin := func() {
		closeStdinOnce.Do(func() {
			if dl, ok := stdin.(interface{ SetWriteDeadline(time.Time) error }); ok {
				_ = dl.SetWriteDeadline(time.Now())
			}
			_ = stdin.Close()
		})
	}
	requestCancelStdin := func() {
		cancelReqOnce.Do(func() {
			close(cancelReqCh)
		})
	}

	// Arm the cancelCh watcher and its 3-second fallback timer BEFORE writing the
	// request to stdin so a helper that stops reading a full stdin pipe can never
	// block cancellation or teardown.
	go func() {
		defer close(cancelWatchDone)
		select {
		case <-cancelCh:
			requestCancelStdin()
			timer := time.NewTimer(3 * time.Second)
			defer timer.Stop()
			select {
			case <-stopCancelWatch:
			case <-ctx.Done():
				interruptAndCloseStdin()
			case <-timer.C:
				cancel()
				interruptAndCloseStdin()
			}
		case <-ctx.Done():
			interruptAndCloseStdin()
		case <-stopCancelWatch:
		}
	}()

	// Write the scan request asynchronously so large requests (> OS pipe buffer)
	// can never block cancelCh handling or stdout progress reading. If writing
	// the request fails (for example a helper closed stdin while holding stdout
	// open), propagate the error and cancel the subprocess immediately.
	var (
		stdinWriteErrMu sync.Mutex
		stdinWriteErr   error
	)
	go func() {
		defer close(stdinWriterDone)
		defer interruptAndCloseStdin()
		if _, werr := stdin.Write(encoded); werr != nil {
			stdinWriteErrMu.Lock()
			stdinWriteErr = werr
			stdinWriteErrMu.Unlock()
			cancel()
			return
		}
		select {
		case <-cancelReqCh:
			_, _ = stdin.Write([]byte("cancel\n"))
		case <-stopStdinCh:
		case <-ctx.Done():
		}
	}()

	var (
		finalPlan     *jobs.LibraryScanPlan
		streamedPlan  *jobs.LibraryScanPlan
		finalProgress *jobs.LibraryScanProgress
		wasCancelled  bool
		errPayload    *ErrorDetail
		gotTerminal   bool
	)

	scanner := bufio.NewScanner(stdout)
	scanner.Buffer(make([]byte, 64<<10), maxDeepScanLineBytes)
scan:
	for scanner.Scan() {
		line := bytes.TrimSpace(scanner.Bytes())
		if len(line) == 0 {
			continue
		}
		var msg deepScanEvent
		if err := json.Unmarshal(line, &msg); err != nil {
			var typeErr *json.UnmarshalTypeError
			if errors.As(err, &typeErr) && typeErr.Field != "" {
				gotTerminal = false
				break scan
			}
			continue
		}
		if msg.Progress != nil {
			progress, err := jobs.DecodeLibraryScanProgress(msg.Progress)
			if err != nil {
				gotTerminal = false
				break scan
			}
			finalProgress = progress
			if onProgress != nil {
				onProgress(*progress)
			}
		}
		// A plan event that doesn't match the response schema fails the scan
		// instead of returning a plan with proposals or files missing.
		var planErr error
		switch msg.Event {
		case "plan_meta":
			streamedPlan, planErr = jobs.DecodeLibraryScanMeta(msg.Meta)
		case "plan_proposal":
			if streamedPlan != nil {
				planErr = streamedPlan.AddProposal(msg.Section, msg.Proposal)
			}
		case "plan_files":
			if msg.Index == nil {
				planErr = errors.New("scan plan files name no proposal")
			} else if streamedPlan != nil {
				planErr = streamedPlan.AddFiles(msg.Section, *msg.Index, msg.Files, msg.Fingerprints)
			}
		case "done":
			if msg.Plan != nil {
				finalPlan, planErr = jobs.DecodeLibraryScanPlan(msg.Plan)
				gotTerminal = planErr == nil
			} else if streamedPlan != nil {
				finalPlan = streamedPlan
				gotTerminal = true
			}
		case "cancelled":
			wasCancelled = true
			gotTerminal = true
		case "error":
			gotTerminal = true
			errPayload = deepScanEventError(msg.Error)
		}
		if planErr != nil {
			gotTerminal = false
			break scan
		}
	}

	scanErr := scanner.Err()
	if scanErr != nil || !gotTerminal {
		// Unblock and terminate child tree synchronously on framing/oversized-line
		// errors so Wait() cannot reap early or hang with the child blocked on stdout.
		requestCancelStdin()
		cancel()
		interruptAndCloseStdin()
		_ = proc.Terminate()
		_ = stdout.Close()
	}

	close(stopStdinCh)
	interruptAndCloseStdin()
	<-stdinWriterDone
	waitErr := proc.Wait()
	close(stopCancelWatch)
	<-cancelWatchDone

	stdinWriteErrMu.Lock()
	writeFailed := stdinWriteErr != nil
	stdinWriteErrMu.Unlock()

	if scanErr != nil || !gotTerminal || writeFailed {
		select {
		case <-cancelCh:
			return nil, finalProgress, true, nil
		default:
			if parentCtx.Err() != nil {
				return nil, finalProgress, true, nil
			}
			if writeFailed {
				if errPayload != nil {
					return nil, finalProgress, false, errPayload
				}
				return nil, finalProgress, false, &ErrorDetail{Code: "internal", Message: "Could not start the scan."}
			}
			return nil, finalProgress, false, &ErrorDetail{Code: "internal", Message: "The scan failed."}
		}
	}
	if waitErr != nil && !wasCancelled && errPayload == nil {
		if parentCtx.Err() != nil {
			return nil, finalProgress, true, nil
		}
		select {
		case <-cancelCh:
			return nil, finalProgress, true, nil
		default:
		}
		return nil, finalProgress, false, &ErrorDetail{Code: "internal", Message: "The scan failed."}
	}
	return finalPlan, finalProgress, wasCancelled, errPayload
}

// deepScanEvent is one line of the scan helper's output.
type deepScanEvent struct {
	Event        string          `json:"event"`
	Progress     json.RawMessage `json:"progress"`
	Meta         json.RawMessage `json:"meta"`
	Section      string          `json:"section"`
	Proposal     json.RawMessage `json:"proposal"`
	Index        *int            `json:"index"`
	Files        json.RawMessage `json:"files"`
	Fingerprints json.RawMessage `json:"fingerprints"`
	Plan         json.RawMessage `json:"plan"`
	Error        json.RawMessage `json:"error"`
}

func deepScanEventError(raw json.RawMessage) *ErrorDetail {
	var fields map[string]any
	_ = json.Unmarshal(raw, &fields)
	detail := &ErrorDetail{Code: "internal", Message: "The scan failed."}
	if code, _ := fields["code"].(string); code != "" {
		detail.Code = code
	}
	if message, _ := fields["message"].(string); message != "" {
		detail.Message = message
	}
	return detail
}

func (s *Server) handleNativeLibraryScanStatus(w http.ResponseWriter, r *http.Request, ws workspaceSnapshot, scanID string) {
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "bad_length", Message: "This route does not accept a request body."}, true)
		return
	}
	if r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Folder scans do not accept query parameters."}, true)
		return
	}
	view, herr := s.libraryScans.Status(ws.generation, scanID)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, view)
}

func (s *Server) handleNativeLibraryScanCancel(w http.ResponseWriter, r *http.Request, ws workspaceSnapshot, scanID string) {
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "bad_length", Message: "This route does not accept a request body."}, true)
		return
	}
	if r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Folder scans do not accept query parameters."}, true)
		return
	}
	view, herr := s.libraryScans.Cancel(ws.generation, scanID)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, view)
}

func buildDecidedImportPlan(retained *jobs.LibraryScanPlan, rawDecisions any) (map[string]any, *auth.HTTPError) {
	decisions, ok := rawDecisions.([]any)
	if !ok {
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected a list of decisions."}
	}
	type proposalRef struct {
		section  string
		sampleID string
	}
	proposals := make(map[string]proposalRef)
	pathsByID := make(map[int]string)
	addProposals := func(section string, items []jobs.LibraryScanProposal) {
		for _, item := range items {
			proposals[item.Key] = proposalRef{section: section, sampleID: item.SampleID}
			for _, file := range item.Files {
				if fid, ok := jsonIntValue(file.ID); ok {
					pathsByID[fid] = file.Path
				}
			}
		}
	}
	addProposals("entries", retained.Entries)
	addProposals("singlets", retained.Singlets)

	decided := map[string]any{
		"schema":   libraryPlanSchema,
		"entries":  []any{},
		"singlets": []any{},
	}
	usedKeys := make(map[string]struct{})
	usedIDs := make(map[int]struct{})

	for _, rawDec := range decisions {
		dec, ok := rawDec.(map[string]any)
		if !ok {
			return nil, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected a decision for a proposal."}
		}
		for k := range dec {
			switch k {
			case "key", "person_id", "name", "lab", "generated":
			default:
				return nil, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected a decision for a proposal."}
			}
		}
		key, okKey := dec["key"].(string)
		pref, exists := proposals[key]
		if !okKey || !exists {
			return nil, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Unknown or repeated proposal in decisions."}
		}
		if _, dup := usedKeys[key]; dup {
			return nil, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Unknown or repeated proposal in decisions."}
		}
		usedKeys[key] = struct{}{}

		personID := ""
		if v, has := dec["person_id"]; has {
			s, ok := v.(string)
			if !ok {
				return nil, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected a person ID or name."}
			}
			personID = s
		}
		name := ""
		if v, has := dec["name"]; has {
			s, ok := v.(string)
			if !ok {
				return nil, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected a person ID or name."}
			}
			name = s
		}

		var listed []any
		for _, origin := range []string{"lab", "generated"} {
			rawChosen, has := dec[origin]
			if !has {
				continue
			}
			chosen, ok := rawChosen.([]any)
			if !ok {
				return nil, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: fmt.Sprintf("Expected a list of %s file IDs.", origin)}
			}
			for _, rawID := range chosen {
				fid, ok := jsonIntValue(rawID)
				if !ok {
					return nil, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Unknown or repeated file ID in decisions."}
				}
				path, exists := pathsByID[fid]
				if !exists {
					return nil, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Unknown or repeated file ID in decisions."}
				}
				if _, dup := usedIDs[fid]; dup {
					return nil, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Unknown or repeated file ID in decisions."}
				}
				if len(usedIDs) >= maxLibraryImportFiles {
					return nil, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "An import can name at most 50,000 files."}
				}
				usedIDs[fid] = struct{}{}
				entry := map[string]any{
					"path":   path,
					"origin": origin,
				}
				if fp, ok := retained.Fingerprints[strconv.Itoa(fid)]; ok {
					entry["fingerprint"] = fp
				}
				listed = append(listed, entry)
			}
		}
		if listed == nil {
			listed = []any{}
		}
		decided[pref.section] = append(decided[pref.section].([]any), map[string]any{
			"name":                 name,
			"sample_id":            pref.sampleID,
			"merge_into_person_id": personID,
			"files":                listed,
		})
	}
	return decided, nil
}

func jsonIntValue(v any) (int, bool) {
	switch t := v.(type) {
	case json.Number:
		if strings.ContainsAny(string(t), ".eE") {
			return 0, false
		}
		n, err := strconv.Atoi(string(t))
		return n, err == nil
	case float64:
		if math.Trunc(t) != t || t < math.MinInt32 || t > math.MaxInt32 {
			return 0, false
		}
		return int(t), true
	case int:
		return t, true
	default:
		return 0, false
	}
}

func (s *Server) handleNativeLibraryImport(w http.ResponseWriter, r *http.Request, ws workspaceSnapshot, lib *library.Service) {
	if r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Library imports do not accept query parameters."}, true)
		return
	}
	mgRoot := lib.MyGenomesRoot()
	if strings.TrimSpace(mgRoot) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "My Genomes library is not configured on this server."}, true)
		return
	}
	if lib.StateDirInAllowedRoots() {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Code: "library_read_only", Message: "Library edits need state outside the genome folders."}, true)
		return
	}

	raw, herr := s.readBoundedJSONBody(r)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	body, herr := parseJSONObjectPreserveNumbers(raw)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}

	rawScanID, hasScanID := body["scan_id"]
	var (
		scanID   string
		plan     map[string]any
		retained bool
	)
	if hasScanID && rawScanID != nil {
		for k := range body {
			switch k {
			case "version", "scan_id", "decisions":
			default:
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected a version, scan ID and decisions."}, true)
				return
			}
		}
		sid, ok := rawScanID.(string)
		if !ok || !libraryScanIDRe.MatchString(sid) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected a version, scan ID and decisions."}, true)
			return
		}
		scanID = sid
		retained = true
	} else {
		for k := range body {
			switch k {
			case "version", "plan":
			default:
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected a version and scan plan."}, true)
				return
			}
		}
		p, ok := body["plan"].(map[string]any)
		if !ok || p == nil || p["schema"] != libraryPlanSchema {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: fmt.Sprintf("Expected a valid scan plan (%s).", libraryPlanSchema)}, true)
			return
		}
		plan = p
	}

	version, okVer := body["version"].(string)
	if !okVer || !libraryVersionHexRe.MatchString(version) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected a library version."}, true)
		return
	}

	callCtx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	var jobEpoch uint64
	if ws.nativeJobs != nil {
		jobEpoch = ws.nativeJobs.FinishedGeneration()
	}

	var (
		imported   []jobs.LibraryImportItem
		importHerr *auth.HTTPError
		importJerr error
	)
	receipt, mutErr := lib.RunExternalMutation(callCtx, version, library.SnapshotOptions{JobEpoch: jobEpoch}, func(mctx library.ExternalMutationContext) error {
		if !s.isCurrentWorkspace(ws.generation) {
			importHerr = &auth.HTTPError{Status: http.StatusConflict, Code: "workspace_changed", Message: "The job server changed. Refresh and try again."}
			return errors.New("workspace_changed")
		}
		if strings.TrimSpace(mctx.MyGenomesRoot) == "" {
			importHerr = &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "My Genomes library is not configured on this server."}
			return errors.New("missing_mygenomes_root")
		}

		importPlan := plan
		if retained {
			scanVersion, retainedPlan, pherr := s.libraryScans.Plan(ws.generation, scanID)
			if pherr != nil {
				importHerr = pherr
				return errors.New("scan_unavailable")
			}
			if scanVersion != version {
				importHerr = &auth.HTTPError{Status: http.StatusConflict, Code: "library_changed", Message: "The library changed since this scan."}
				return errors.New("library_changed")
			}
			var dherr *auth.HTTPError
			importPlan, dherr = buildDecidedImportPlan(retainedPlan, body["decisions"])
			if dherr != nil {
				importHerr = dherr
				return errors.New("invalid_decisions")
			}
		}

		marks, mherr := s.readRegistryOriginsForScan(callCtx, lib)
		if mherr != nil {
			importHerr = mherr
			return errors.New("registry_unreadable")
		}

		seenRoots := make(map[string]struct{}, len(mctx.AllowedRoots)+len(mctx.BrowseRoots))
		scanRoots := make([]string, 0, len(mctx.AllowedRoots)+len(mctx.BrowseRoots))
		for _, list := range [][]string{mctx.AllowedRoots, mctx.BrowseRoots} {
			for _, rt := range list {
				if rt == "" {
					continue
				}
				if _, dup := seenRoots[rt]; dup {
					continue
				}
				seenRoots[rt] = struct{}{}
				scanRoots = append(scanRoots, rt)
			}
		}

		pctx := s.buildPreflightContextForWorkspace(ws, true)
		pctx.Allowed = append([]string(nil), mctx.AllowedRoots...)
		res, supported, err := jobs.RunLibraryImport(callCtx, s.preflight, jobs.LibraryImportRequest{
			Plan:            importPlan,
			Retained:        retained,
			MyGenomesRoot:   mctx.MyGenomesRoot,
			ScanRoots:       scanRoots,
			RegistryOrigins: marks,
			Context:         pctx,
		})
		if !supported {
			importHerr = &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "upstream_unavailable", Message: "Library import helper is unavailable."}
			return errors.New("unsupported")
		}
		if err != nil {
			importJerr = err
			return err
		}
		imported = res
		if retained {
			s.libraryScans.Release(ws.generation, scanID)
		}
		return nil
	})
	if mutErr != nil {
		if importHerr != nil {
			writeHTTPError(w, importHerr, true)
			return
		}
		if importJerr != nil {
			writeJobsError(w, importJerr, true)
			return
		}
		if ae, ok := library.AsAPIError(mutErr); ok {
			writeHTTPError(w, &auth.HTTPError{Status: ae.Status, Code: ae.Code, Message: ae.Message}, true)
			return
		}
		if !s.isCurrentWorkspace(ws.generation) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Code: "workspace_changed", Message: "The job server changed. Refresh and try again."}, true)
			return
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Code: "internal", Message: "Could not complete library import."}, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, LibraryImportResult{
		Version:         receipt.Version,
		RefreshRequired: receipt.RefreshRequired,
		Imported:        imported,
	})
}

func (s *Server) handleNativeLibrarySuggest(w http.ResponseWriter, r *http.Request, ws workspaceSnapshot, lib *library.Service) {
	if r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Choose a genome file to compare."}, true)
		return
	}
	raw, herr := s.readBoundedJSONBody(r)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	body, herr := parseJSONObjectPreserveNumbers(raw)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	if len(body) != 3 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Choose a genome file to compare."}, true)
		return
	}
	rootStr, ok1 := body["root"].(string)
	pathStr, ok2 := body["path"].(string)
	idStr, ok3 := body["id"].(string)
	if !ok1 || !ok2 || !ok3 ||
		len(rootStr) < 1 || len(rootStr) > 4096 ||
		len(pathStr) < 1 || len(pathStr) > 4096 ||
		len(idStr) < 1 || len(idStr) > 4096 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Choose a genome file to compare."}, true)
		return
	}
	if !suggestUUIDv4Re.MatchString(idStr) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Choose a lowercase UUIDv4 comparison ID."}, true)
		return
	}

	pyEval := jobs.UnwrapPythonPreflight(s.preflight)
	if pyEval == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "comparison_unavailable", Message: "Library comparison worker is unavailable."}, true)
		return
	}

	// Hold the workspace admission gate for the duration of POST /v1/library/suggest (#2254),
	// while DELETE /v1/library/suggest remains unblocked.
	if ws.admissionGate != nil {
		select {
		case ws.admissionGate <- struct{}{}:
			defer func() { <-ws.admissionGate }()
		case <-r.Context().Done():
			return
		}
	}

	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Code: "workspace_changed", Message: "The job server changed. Refresh and try again."}, true)
		return
	}

	callCtx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	pyExec, pyEnv, pyCwd, runtimeErr := pyEval.ResolvePythonRuntime()
	if runtimeErr != nil {
		writeJobsError(w, runtimeErr, true)
		return
	}
	report, rherr := s.comparisonSlot.RunPreparedWithRuntime(
		callCtx,
		pyExec,
		pyEnv,
		pyCwd,
		idStr,
		func(runCtx context.Context) ([]byte, *auth.HTTPError) {
			preview, snapErr := lib.SuggestPreviewSnapshot(runCtx)
			if snapErr != nil {
				if runCtx.Err() != nil {
					return nil, nil
				}
				return nil, &auth.HTTPError{
					Status:  http.StatusServiceUnavailable,
					Code:    "comparison_unavailable",
					Message: "The comparison did not finish.",
				}
			}
			reqPayload, err := json.Marshal(map[string]any{
				"root":             rootStr,
				"path":             pathStr,
				"library_roots":    lib.AllowedRoots(),
				"browse_roots":     lib.BrowseRoots(),
				"registry_path":    lib.RegistryPath(),
				"config_path":      s.explicitConfigFilePath(),
				"workspace_dir":    s.activeWorkspaceDir(),
				"reference":        nil,
				"library_snapshot": buildSuggestPreviewPayload(preview),
			})
			if err != nil {
				return nil, &auth.HTTPError{
					Status:  http.StatusInternalServerError,
					Code:    "internal",
					Message: "Could not encode comparison request.",
				}
			}
			return reqPayload, nil
		},
	)
	if rherr != nil {
		writeHTTPError(w, rherr, true)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, suggestionResponse(report))
}

// suggestionResponse accepts only validated or locally interrupted reports.
// Numbers retain the validator's float64 representation rather than narrowing
// integer-valued fields, which could change large values or negative-zero bytes.
func suggestionResponse(report map[string]any) any {
	// The validator also accepts five-key reports without reason, with an
	// arbitrary extra key instead. Keep their original map bytes unchanged.
	if _, hasReason := report["reason"]; !hasReason {
		return report
	}
	comparedValue := report["compared"]
	if value, ok := comparedValue.(int); ok {
		comparedValue = float64(value) // Locally interrupted reports use integer zero.
	}
	compared := comparedValue.(float64)
	var reason *string
	if value, ok := report["reason"].(string); ok {
		reason = &value
	}
	matches := report["matches"].([]any)
	evidence := make([]LibrarySuggestionEvidence, len(matches))
	for i, item := range matches {
		match := item.(map[string]any)
		evidence[i] = LibrarySuggestionEvidence{
			PersonID:          match["person_id"].(string),
			Confidence:        match["confidence"].(string),
			SharedSites:       match["shared_sites"].(float64),
			Chromosomes:       match["chromosomes"].(float64),
			Relatedness:       match["relatedness"].(float64),
			OpposingGenotypes: match["opposing_genotypes"].(float64),
		}
	}
	return LibrarySuggestion{
		Status:     report["status"].(string),
		Reason:     reason,
		Compared:   compared,
		Matches:    evidence,
		Incomplete: report["incomplete"].(bool),
	}
}

func buildSuggestPreviewPayload(preview *library.SuggestPreview) map[string]any {
	encodeFiles := func(files []library.SuggestPreviewFile) []map[string]any {
		out := make([]map[string]any, 0, len(files))
		for _, f := range files {
			if f.Kind != library.KindVCF || f.Location == "" {
				continue
			}
			out = append(out, map[string]any{
				"id":         f.ID,
				"kind":       string(f.Kind),
				"location":   f.Location,
				"size_bytes": f.SizeBytes,
				"status":     string(f.Status),
			})
		}
		return out
	}
	people := make([]map[string]any, 0)
	unassigned := make([]map[string]any, 0)
	truncated := false
	if preview != nil {
		truncated = preview.Truncated
		for _, p := range preview.People {
			vcfs := encodeFiles(p.Files)
			if len(vcfs) == 0 {
				continue
			}
			people = append(people, map[string]any{
				"id":    p.ID,
				"files": vcfs,
			})
		}
		unassigned = encodeFiles(preview.Unassigned)
	}
	return map[string]any{
		"truncated":  truncated,
		"people":     people,
		"unassigned": unassigned,
	}
}

func (s *Server) handleNativeLibrarySuggestCancel(w http.ResponseWriter, r *http.Request) {
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "bad_length", Message: "This route does not accept a request body."}, true)
		return
	}
	q := r.URL.Query()
	vals := q["id"]
	if len(q) != 1 || len(vals) != 1 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Choose the comparison to cancel."}, true)
		return
	}
	if !suggestUUIDv4Re.MatchString(vals[0]) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Choose a lowercase UUIDv4 comparison ID."}, true)
		return
	}
	s.comparisonSlot.Cancel(vals[0])
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}
