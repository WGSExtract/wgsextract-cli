package server

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const (
	maxClassicRecentActions = 50
	jobServerReqTimeout     = 15 * time.Second
	jobCancelWaitTimeout    = 30 * time.Second
)

var (
	errJobCancelled     = errors.New("Process cancelled.")
	errJobStatusUnknown = errors.New("job status could not be confirmed")
)

type jobStatusUnknownError struct {
	jobID string
}

func (e *jobStatusUnknownError) Error() string {
	if e.jobID != "" {
		return "Job status could not be confirmed: " + e.jobID
	}
	return "Job status could not be confirmed"
}

func (e *jobStatusUnknownError) Unwrap() error { return errJobStatusUnknown }

func newUUIDv4() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	return fmt.Sprintf("%s-%s-%s-%s-%s",
		hex.EncodeToString(b[0:4]),
		hex.EncodeToString(b[4:6]),
		hex.EncodeToString(b[6:8]),
		hex.EncodeToString(b[8:10]),
		hex.EncodeToString(b[10:16]),
	)
}

func renderServerOperationParams(op map[string]any, resolvedCtx runner.CommandContext) (string, map[string]any) {
	operation, _ := op["operation"].(string)
	operation = strings.TrimSpace(operation)
	params := make(map[string]any)
	rawParams, _ := op["parameters"].(map[string]any)
	for k, v := range rawParams {
		if sv, ok := v.(string); ok {
			rendered := strings.TrimSpace(runner.Interpolate(sv, resolvedCtx))
			if rendered != "" {
				params[k] = rendered
			}
			continue
		}
		params[k] = v
	}
	return operation, params
}

// A nil owner without an error selects the local command fallback. Managed
// startup publishes a new generation, so drop the first lease before startup.
func (s *Server) acquireActionWorkspace(ctx context.Context, bundleGen int64) (*workspaceLease, error) {
	owner, err := s.acquireWorkspace()
	if err != nil {
		return nil, err
	}
	ws := owner.mustSnapshot()
	if ws.upstream != nil && ws.upstreamToken != "" {
		return owner, nil
	}
	owner.Release()
	if _, err := s.ensureManagedJobServerForGen(ctx, bundleGen); err != nil {
		return nil, nil
	}
	owner, err = s.acquireWorkspace()
	if err != nil {
		return nil, err
	}
	ws = owner.mustSnapshot()
	if ws.upstream == nil || ws.upstreamToken == "" {
		owner.Release()
		return nil, nil
	}
	return owner, nil
}

func (s *Server) runActionPreferringServer(
	ctx context.Context,
	action runner.ActionSpec,
	cmdCtx runner.CommandContext,
	bundleRoot string,
	bundleGen int64,
	manifest *runner.BundleManifest,
	resultSpec *runner.ResultDocumentSpec,
	validatePlaceholders bool,
	historyJobID string,
	registerStop func(func()),
	emit func(ev map[string]any),
) (runner.ActionRunResult, error) {
	if action.ServerOperation != nil && ctx.Err() == nil {
		operation, _ := action.ServerOperation["operation"].(string)
		operation = strings.TrimSpace(operation)
		if operation != "" && !strings.Contains(operation, "..") {
			resolvedCtx, err := runner.ContextWithFileState(ctx, cmdCtx, bundleRoot, s.cfg.IsOnlineOnlyPath)
			if err != nil {
				return runner.ActionRunResult{}, err
			}
			_, params := renderServerOperationParams(action.ServerOperation, resolvedCtx)

			// Enforce server-side online-only checks on EVERY parameter value AND command input before dispatching.
			for _, v := range params {
				if sv, ok := v.(string); ok {
					for _, p := range runner.SplitPathList(sv) {
						if err := runner.CheckOnlineOnlyPath(ctx, p, bundleRoot, s.cfg.IsOnlineOnlyPath); err != nil {
							return runner.ActionRunResult{}, err
						}
					}
				}
			}
			if action.Command != nil {
				renderedCmd := runner.RenderedCommand(*action.Command, resolvedCtx)
				if err := runner.CheckCommandInputsOnlineOnly(ctx, action.Command, resolvedCtx, "", renderedCmd.Arguments, bundleRoot, s.cfg.IsOnlineOnlyPath); err != nil {
					return runner.ActionRunResult{}, err
				}
			}

			owner, err := s.acquireActionWorkspace(ctx, bundleGen)
			if err != nil {
				return runner.ActionRunResult{}, errJobCancelled
			}
			if owner != nil {
				res, handled, serr := func() (runner.ActionRunResult, bool, error) {
					defer owner.Release()
					return s.dispatchServerOperation(ctx, owner.mustSnapshot(), operation, params, action.ResultCard, resultSpec, historyJobID, registerStop, emit)
				}()
				if handled {
					return res, serr
				}
			}
		}
	}

	return runner.RunAction(ctx, action, cmdCtx, bundleRoot, s.pm, func(ev runner.ActionEvent) {
		if ev.Type == "start" {
			m := map[string]any{
				"type":      "start",
				"command":   ev.Command,
				"startedAt": ev.StartedAt,
			}
			if historyJobID != "" {
				m["historyJobID"] = historyJobID
			}
			emit(m)
			return
		}
		if ev.Type == "complete" && ev.Result != nil {
			if ev.Result.ResultDocument != nil {
				s.RememberResultPaths(bundleRoot, ev.Result.ResultDocument.Paths()...)
				s.saveLastResultDocument(bundleRoot, ev.Result.ResultDocument)
			}
			ev.Result.LastResultDocumentPaths = s.readLastResultDocPaths(bundleRoot)
			emit(map[string]any{"type": "complete", "result": ev.Result})
			return
		}
		raw, err := json.Marshal(ev)
		if err != nil {
			return
		}
		var m map[string]any
		if json.Unmarshal(raw, &m) == nil {
			emit(m)
		}
	}, runner.ActionOptions{
		Manifest:             manifest,
		ResultSpec:           resultSpec,
		ExtraEnv:             s.classicCLIExtraEnv(ctx, nil),
		UsersWorkspace:       s.activeWorkspaceDir(),
		AppDataDir:           s.cfg.AppSupportDir,
		ValidatePlaceholders: validatePlaceholders,
		IsOnlineOnlyPath:     s.cfg.IsOnlineOnlyPath,
	})
}

func (s *Server) dispatchServerOperation(
	ctx context.Context,
	ws workspaceSnapshot,
	operation string,
	params map[string]any,
	card bool,
	resultSpec *runner.ResultDocumentSpec,
	historyJobID string,
	registerStop func(func()),
	emit func(ev map[string]any),
) (res runner.ActionRunResult, handled bool, err error) {
	releaseAdmission := func() {}
	// Acquire workspace admission gate.
	if ws.admissionGate != nil {
		select {
		case ws.admissionGate <- struct{}{}:
			releaseAdmission = sync.OnceFunc(func() { <-ws.admissionGate })
			defer releaseAdmission()
		case <-ctx.Done():
			return runner.ActionRunResult{}, true, errJobCancelled
		case <-ws.ctx.Done():
			return runner.ActionRunResult{}, false, nil
		}
	}
	if !s.isCurrentWorkspace(ws.generation) {
		return runner.ActionRunResult{}, false, nil
	}

	clientJobID := newUUIDv4()
	emit(map[string]any{"type": "submission-pending", "jobID": clientJobID})

	reqBody := make(map[string]any, len(params)+2)
	for k, v := range params {
		reqBody[k] = v
	}
	reqBody["network"] = s.effectiveNetworkMode()
	if card {
		reqBody["card"] = true
	}
	encodedBody, err := json.Marshal(reqBody)
	if err != nil {
		return runner.ActionRunResult{}, true, err
	}

	submitURL := url.URL{
		Scheme: ws.upstream.Scheme,
		Host:   ws.upstream.Host,
		Path:   "/v1/ops/" + strings.TrimPrefix(operation, "/"),
	}
	submitCtx, submitCancel := context.WithTimeout(ctx, jobServerReqTimeout)
	defer submitCancel()
	stopWatch := context.AfterFunc(ws.ctx, submitCancel)
	defer stopWatch()

	req, err := http.NewRequestWithContext(submitCtx, http.MethodPost, submitURL.String(), bytes.NewReader(encodedBody))
	if err != nil {
		return runner.ActionRunResult{}, true, err
	}
	req.Header.Set("Authorization", "Bearer "+ws.upstreamToken)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-WGSE-Job-ID", clientJobID)

	resp, err := s.upstreamClient.Do(req)
	if err != nil {
		if errors.Is(err, context.Canceled) {
			return runner.ActionRunResult{}, true, errJobCancelled
		}
		// Only a failed dial proves we didn't deliver the submission.
		var opErr *net.OpError
		if errors.As(err, &opErr) && opErr.Op == "dial" {
			return runner.ActionRunResult{}, false, nil
		}
		return runner.ActionRunResult{}, true, &jobStatusUnknownError{jobID: clientJobID}
	}
	respBytes, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	resp.Body.Close()
	releaseAdmission()

	if resp.StatusCode == http.StatusNotFound || resp.StatusCode == http.StatusServiceUnavailable {
		// Operation not supported by this job server -> fall back to local command runner.
		return runner.ActionRunResult{}, false, nil
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		msg := extractUpstreamErrorMessage(respBytes, resp.StatusCode)
		return runner.ActionRunResult{}, true, errors.New(msg)
	}

	var accepted struct {
		ID  string `json:"id"`
		Job *struct {
			ID string `json:"id"`
		} `json:"job"`
	}
	if err := json.Unmarshal(respBytes, &accepted); err != nil {
		return runner.ActionRunResult{}, true, &jobStatusUnknownError{jobID: clientJobID}
	}
	jobID := accepted.ID
	if jobID == "" && accepted.Job != nil {
		jobID = accepted.Job.ID
	}
	if jobID == "" {
		return runner.ActionRunResult{}, true, &jobStatusUnknownError{jobID: clientJobID}
	}

	startedAt := time.Now().UTC().Format(time.RFC3339Nano)
	paramsJSON, _ := json.Marshal(params)
	cmdSummary := operation + " " + string(paramsJSON)

	followCtx, followCancel := context.WithCancel(context.Background())
	defer followCancel()

	// The registered stop callback and its DELETE may outlive this action.
	cancelURL := url.URL{Scheme: ws.upstream.Scheme, Host: ws.upstream.Host, Path: "/v1/jobs/" + jobID}
	token := ws.upstreamToken
	var cancelOnce sync.Once
	requestServerCancel := func() {
		cancelOnce.Do(func() {
			go func() {
				cCtx, cCancel := context.WithTimeout(context.Background(), jobServerReqTimeout)
				defer cCancel()
				dreq, derr := http.NewRequestWithContext(cCtx, http.MethodDelete, cancelURL.String(), nil)
				if derr == nil {
					dreq.Header.Set("Authorization", "Bearer "+token)
					if dresp, err := s.upstreamClient.Do(dreq); err == nil {
						_, _ = io.Copy(io.Discard, io.LimitReader(dresp.Body, 4<<10))
						dresp.Body.Close()
					}
				}
				time.AfterFunc(jobCancelWaitTimeout, followCancel)
			}()
		})
	}
	if registerStop != nil {
		registerStop(requestServerCancel)
	}

	stopParent := context.AfterFunc(ctx, requestServerCancel)
	defer stopParent()
	stopWs := context.AfterFunc(ws.ctx, followCancel)
	defer stopWs()

	startEvent := map[string]any{
		"type":      "start",
		"command":   cmdSummary,
		"startedAt": startedAt,
		"jobID":     jobID,
	}
	if historyJobID != "" {
		startEvent["historyJobID"] = historyJobID
	}
	emit(startEvent)

	stdoutBuf := runner.NewTailBuffer(1 << 20)
	writeOut := func(text string) {
		_, _ = stdoutBuf.Write([]byte(text))
		emit(map[string]any{"type": "output", "stream": "stdout", "text": text})
	}

	// Follow SSE events until stream ends or job finishes.
	s.followJobEvents(followCtx, ws, jobID, writeOut)

	// Confirm terminal job state via GET /v1/jobs/<id>.
	jobObj, jerr := s.fetchJobRecord(ws, jobID)
	if jerr != nil {
		return runner.ActionRunResult{}, true, &jobStatusUnknownError{jobID: jobID}
	}
	status, _ := jobObj["status"].(string)
	if status == "cancelled" || status == "canceled" {
		return runner.ActionRunResult{}, true, errJobCancelled
	}
	if status != "succeeded" && status != "failed" && status != "interrupted" {
		return runner.ActionRunResult{}, true, &jobStatusUnknownError{jobID: jobID}
	}

	s.streamJobLog(followCtx, ws, jobID, writeOut)

	stderrText := ""
	if rawErr := jobObj["error"]; rawErr != nil {
		if em, ok := rawErr.(map[string]any); ok {
			if msg, ok := em["message"].(string); ok {
				stderrText = msg + "\n"
			}
		} else if es, ok := rawErr.(string); ok && es != "" {
			stderrText = es + "\n"
		}
		if stderrText != "" {
			emit(map[string]any{"type": "output", "stream": "stderr", "text": stderrText})
		}
	}

	exitCode := 1
	if ec, ok := jobObj["exit_code"].(float64); ok {
		exitCode = int(ec)
	} else if status == "succeeded" {
		exitCode = 0
	}

	actionRes := runner.ActionRunResult{
		ProcessResult: runner.ProcessResult{
			ExitCode:        &exitCode,
			Stdout:          stdoutBuf.Text(),
			Stderr:          stderrText,
			StdoutTruncated: stdoutBuf.Truncated(),
		},
		StartedAt:  startedAt,
		FinishedAt: time.Now().UTC().Format(time.RFC3339Nano),
		Command:    cmdSummary,
	}

	if resultSpec != nil {
		actionRes.HasResultDocument = true
		if rawResult, ok := jobObj["result"].(map[string]any); ok && rawResult != nil {
			enriched := make(map[string]any, len(rawResult)+1)
			enriched["schema"] = resultSpec.Format
			for k, v := range rawResult {
				enriched[k] = v
			}
			actionRes.ResultDocument = runner.ParseResultDocument(enriched, resultSpec.Format)
		}
	}

	bundleRoot := s.activeBundleRoot()
	if actionRes.ResultDocument != nil {
		s.RememberResultPaths(bundleRoot, actionRes.ResultDocument.Paths()...)
		s.saveLastResultDocument(bundleRoot, actionRes.ResultDocument)
	}
	actionRes.LastResultDocumentPaths = s.readLastResultDocPaths(bundleRoot)

	resCopy := actionRes
	emit(map[string]any{"type": "complete", "result": &resCopy})
	return actionRes, true, nil
}

func (s *Server) followJobEvents(ctx context.Context, ws workspaceSnapshot, jobID string, writeOut func(string)) {
	_ = s.readUpstreamJobEvents(ctx, ws, jobID, 512*1024, func(eventType, raw string) {
		var payload map[string]any
		if json.Unmarshal([]byte(raw), &payload) == nil && payload != nil {
			if line := formatJobEventLine(eventType, payload); line != "" {
				writeOut(line + "\n")
			}
		}
	})
}

func formatJobEventLine(eventType string, data map[string]any) string {
	if eventType == "status" {
		if st, ok := data["status"].(string); ok && st != "" {
			return "[job] " + st
		}
	}
	if eventType == "progress" {
		var parts []string
		if st, ok := data["stage"].(string); ok && st != "" {
			parts = append(parts, st)
		}
		if msg, ok := data["message"].(string); ok && msg != "" {
			parts = append(parts, msg)
		}
		frac := ""
		if f, ok := data["fraction"].(float64); ok {
			frac = fmt.Sprintf(" (%d%%)", int(f*100+0.5))
		}
		label := strings.Join(parts, ": ")
		if label != "" || frac != "" {
			return "[progress] " + label + frac
		}
	}
	return ""
}

func (s *Server) fetchJobRecord(ws workspaceSnapshot, jobID string) (map[string]any, error) {
	ctx, cancel := context.WithTimeout(context.Background(), jobServerReqTimeout)
	defer cancel()
	u := url.URL{Scheme: ws.upstream.Scheme, Host: ws.upstream.Host, Path: "/v1/jobs/" + jobID}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u.String(), nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+ws.upstreamToken)
	resp, err := s.upstreamClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("status %d", resp.StatusCode)
	}
	var obj map[string]any
	if err := json.NewDecoder(io.LimitReader(resp.Body, 4<<20)).Decode(&obj); err != nil {
		return nil, err
	}
	return obj, nil
}

func (s *Server) streamJobLog(ctx context.Context, ws workspaceSnapshot, jobID string, writeOut func(string)) {
	ctx, cancel := context.WithTimeout(ctx, jobServerReqTimeout)
	defer cancel()
	u := url.URL{Scheme: ws.upstream.Scheme, Host: ws.upstream.Host, Path: "/v1/jobs/" + jobID + "/log"}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u.String(), nil)
	if err != nil {
		return
	}
	req.Header.Set("Authorization", "Bearer "+ws.upstreamToken)
	resp, err := s.upstreamClient.Do(req)
	if err != nil {
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return
	}

	// Preserve the same preview limit and output order without waiting for the
	// whole log. Keep partial UTF-8 characters together across JSON frames.
	reader := io.LimitReader(resp.Body, 1<<20)
	buf := make([]byte, 32<<10)
	pending := 0
	var last byte = '\n'
	for {
		count, err := reader.Read(buf[pending:])
		count += pending
		end := count
		if err == nil && count > 0 {
			start := count - 1
			for start > 0 && count-start < utf8.UTFMax && !utf8.RuneStart(buf[start]) {
				start--
			}
			if !utf8.FullRune(buf[start:count]) {
				end = start
			}
		}
		if end > 0 {
			writeOut(string(buf[:end]))
			last = buf[end-1]
		}
		if err != nil {
			break
		}
		pending = copy(buf, buf[end:count])
	}
	if last != '\n' {
		writeOut("\n")
	}
}

func extractUpstreamErrorMessage(raw []byte, status int) string {
	var obj map[string]any
	if json.Unmarshal(raw, &obj) == nil && obj != nil {
		if errMap, ok := obj["error"].(map[string]any); ok {
			if msg, ok := errMap["message"].(string); ok && msg != "" {
				return msg
			}
		}
		if msg, ok := obj["error"].(string); ok && msg != "" {
			return msg
		}
	}
	return fmt.Sprintf("Job server refused request (HTTP %d).", status)
}

func (s *Server) recordRunHistoryEntry(bundleRoot string, bundleGen int64, entry map[string]any) {
	if bundleRoot == "" || entry == nil {
		return
	}
	_, _ = s.saveBundleStatePatch(bundleRoot, map[string]any{"finishedJob": entry}, func() error {
		s.bundleMu.RLock()
		defer s.bundleMu.RUnlock()
		if s.setupContextChanging || s.bundleGeneration != bundleGen || (s.bundleRoot != "" && s.bundleRoot != bundleRoot) {
			return errors.New("stale bundle generation")
		}
		return nil
	})
}

func classicJobPrimaryFile(action *runner.ActionSpec, cmdCtx runner.CommandContext, manifest *runner.BundleManifest) string {
	if action == nil {
		return ""
	}
	firstValue := func(key string) string {
		if key == "" {
			return ""
		}
		for _, p := range runner.SplitPathList(runner.ContextValue(cmdCtx, key)) {
			if p != "" {
				return p
			}
		}
		return ""
	}
	if action.PrimaryInput != "" {
		return firstValue(action.PrimaryInput)
	}
	if manifest == nil || action.Command == nil {
		return ""
	}
	fileControls := make(map[string]struct{})
	for _, page := range manifest.Pages {
		for _, sec := range page.Sections {
			for _, ctrl := range sec.Controls {
				if ctrl.Kind == "path" && ctrl.PathType != "directory" && ctrl.ID != "" {
					fileControls[ctrl.ID] = struct{}{}
				}
			}
		}
	}
	tokens := make([]string, 0, 1+len(action.Command.Arguments)+len(action.Command.OptionalArguments)*2)
	tokens = append(tokens, action.Command.Executable)
	tokens = append(tokens, action.Command.Arguments...)
	for _, opt := range action.Command.OptionalArguments {
		tokens = append(tokens, opt...)
	}
	for _, tok := range tokens {
		for rest := tok; ; {
			start := strings.Index(rest, "{{")
			if start < 0 {
				break
			}
			rest = rest[start+2:]
			end := strings.Index(rest, "}}")
			if end < 0 {
				break
			}
			ph := strings.TrimSpace(rest[:end])
			rest = rest[end+2:]
			key := ph
			if _, ok := fileControls[key]; !ok {
				if idx := strings.LastIndex(key, "."); idx > 0 {
					key = key[:idx]
				}
			}
			if _, ok := fileControls[key]; ok {
				if v := firstValue(key); v != "" {
					return v
				}
			}
		}
	}
	return ""
}

func normalizeClassicJobHistoryEntry(cp map[string]any, table map[string]string) {
	if title, ok := cp["title"].(string); ok {
		if tr, found := table[title]; found {
			cp["title"] = tr
		}
	}
	if kind, ok := cp["kind"].(string); !ok || kind == "" {
		status, _ := cp["status"].(string)
		switch status {
		case "succeeded", "success":
			cp["kind"] = "success"
		case "warning":
			cp["kind"] = "warning"
		case "cancelled":
			cp["kind"] = "cancelled"
		case "unknown":
			cp["kind"] = "unknown"
		default:
			cp["kind"] = "error"
		}
	}
	for _, field := range []string{"startedAt", "finishedAt"} {
		if s, ok := cp[field].(string); ok && s != "" {
			if t, err := time.Parse(time.RFC3339Nano, s); err == nil {
				cp[field] = t.UnixMilli()
			} else if t, err := time.Parse(time.RFC3339, s); err == nil {
				cp[field] = t.UnixMilli()
			}
		}
	}
	if _, ok := cp["warningCount"]; !ok {
		cp["warningCount"] = 0
	}
}

func classicExitCodeSeverity(manifest *runner.BundleManifest, code int) string {
	var rawRef any
	if manifest != nil && manifest.Raw != nil {
		rawRef = manifest.Raw["exitCodeReference"]
	}
	for _, entry := range effectiveExitCodeReference(rawRef, nil) {
		if c, ok := entry["code"].(int); ok && c == code {
			if sev, _ := entry["severity"].(string); sev == "warning" {
				return "warning"
			}
			return "error"
		}
	}
	return "error"
}
