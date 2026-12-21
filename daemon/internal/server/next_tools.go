package server

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log"
	"math"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

const nextToolsCheckTimeout = 45 * time.Second

var (
	toolNameRe          = regexp.MustCompile(`^\w[\w .+()-]{0,47}$`)
	toolVersionRe       = regexp.MustCompile(`(?i)(?:^|[\s(v"'])(\d{1,4}(?:\.\d{1,8}){1,3})(?:$|[\s+()_"'-])`)
	toolEnvNameRe       = regexp.MustCompile(`^[\w-]+$`)
	toolProgressCountRe = regexp.MustCompile(`\((\d+)/(\d+)\)`)
)

type toolCheckProgress struct {
	Checked  int     `json:"checked"`
	Total    int     `json:"total"`
	Group    string  `json:"group,omitempty"`
	Fraction float64 `json:"fraction,omitempty"`
}

func parseToolProbeProgressFields(evType, stage, step, message string, fractionVal float64, hasFraction bool) (toolCheckProgress, bool) {
	if evType != "progress" || stage != "probe" {
		return toolCheckProgress{}, false
	}
	matches := toolProgressCountRe.FindStringSubmatch(message)
	if len(matches) != 3 {
		return toolCheckProgress{}, false
	}
	checked, err1 := strconv.Atoi(matches[1])
	total, err2 := strconv.Atoi(matches[2])
	if err1 != nil || err2 != nil || total <= 0 || checked < 0 || checked > total {
		return toolCheckProgress{}, false
	}
	group := ""
	if step == "mandatory" || step == "optional" {
		group = step
	}
	fraction := float64(checked) / float64(total)
	if hasFraction && !math.IsNaN(fractionVal) && !math.IsInf(fractionVal, 0) && fractionVal >= 0 && fractionVal <= 1 {
		fraction = fractionVal
	}
	return toolCheckProgress{
		Checked:  checked,
		Total:    total,
		Group:    group,
		Fraction: fraction,
	}, true
}

func parseToolProbeProgress(raw []byte) (toolCheckProgress, bool) {
	var event struct {
		Type     string   `json:"type"`
		Stage    string   `json:"stage"`
		Step     string   `json:"step"`
		Message  string   `json:"message"`
		Fraction *float64 `json:"fraction"`
	}
	if err := json.Unmarshal(raw, &event); err != nil {
		return toolCheckProgress{}, false
	}
	frac := 0.0
	hasFrac := false
	if event.Fraction != nil {
		frac = *event.Fraction
		hasFrac = true
	}
	return parseToolProbeProgressFields(event.Type, event.Stage, event.Step, event.Message, frac, hasFrac)
}

func parseJobToolProbeProgress(ev jobs.JobEvent) (toolCheckProgress, bool) {
	frac := 0.0
	hasFrac := false
	if ev.Fraction != nil {
		frac = *ev.Fraction
		hasFrac = true
	}
	return parseToolProbeProgressFields(ev.Type, ev.Stage, ev.Step, ev.Message, frac, hasFrac)
}

// cachedNextTools returns the JSON-encoded tool inventory using the stat-keyed
// singleflight cache (bypassed when force is true). Only "ok" inventories are cached.
func (s *Server) cachedNextTools(ctx context.Context, diagnostics, force bool) (json.RawMessage, error) {
	return s.cachedNextToolsWithProgress(ctx, diagnostics, force, nil)
}

func (s *Server) cachedNextToolsWithProgress(
	ctx context.Context,
	diagnostics, force bool,
	onProgress func(toolCheckProgress),
) (json.RawMessage, error) {
	ws := s.snapshotWorkspace()
	workspace := s.activeWorkspaceDir()
	return s.toolsProbeCache.getOrProbe(
		ctx,
		ws,
		diagnostics,
		force,
		func(epoch uint64) toolsCacheKey {
			return computeToolsCacheKey(ws.generation, epoch, diagnostics, s.currentToolsWatchedPaths())
		},
		func(probeCtx context.Context) (json.RawMessage, bool, error) {
			var inv map[string]any
			if s.cfg.ToolsInventoryProvider != nil {
				var err error
				inv, err = s.cfg.ToolsInventoryProvider(probeCtx, diagnostics)
				if err != nil {
					return nil, false, err
				}
			} else {
				inv = s.checkNextToolsWithProgress(probeCtx, diagnostics, onProgress)
			}
			inv["checkedAt"] = time.Now().UTC().Format(time.RFC3339Nano)
			if probeCtx.Err() == nil && s.isCurrentWorkspace(ws.generation) {
				if err := s.rememberToolsCheck(workspace, inv); err != nil {
					// Errors can include private settings paths; keep the log path-free.
					log.Print("wgsextractd: could not save last programs check")
				}
			}
			isOK := inv["status"] == "ok"
			if diagnostics && isOK {
				enrichToolsWithProvenance(inv)
			}
			raw, err := json.Marshal(inv)
			if err != nil {
				return nil, false, err
			}
			return raw, isOK, nil
		},
	)
}

// checkNextTools runs the production `tools/list` job on the local upstream job server.
func (s *Server) checkNextTools(ctx context.Context, diagnostics bool) map[string]any {
	return s.checkNextToolsWithProgress(ctx, diagnostics, nil)
}

func (s *Server) checkNextToolsWithProgress(ctx context.Context, diagnostics bool, onProgress func(toolCheckProgress)) map[string]any {
	ws := s.snapshotWorkspace()
	if ws.nativeJobs != nil && s.preflight != nil {
		return s.checkNextToolsNative(ctx, ws, diagnostics, onProgress)
	}
	if ws.upstream == nil || ws.upstreamToken == "" {
		return map[string]any{"status": "runtime_unavailable"}
	}

	checkCtx, cancel := context.WithTimeout(ctx, nextToolsCheckTimeout)
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	// Submit `tools/list` under the workspace admission gate with offline mode.
	jobID, submitStatus := s.submitDepsListJob(checkCtx, ws)
	if submitStatus != "" {
		return map[string]any{"status": submitStatus}
	}

	// Acquire a job-result reader lease while following & reading the job result.
	releaseReader := s.acquireResultReader(ws.generation)
	defer releaseReader()

	if err := s.followUpstreamJobEvents(checkCtx, ws, jobID, onProgress); err != nil {
		if errors.Is(err, context.DeadlineExceeded) || checkCtx.Err() == context.DeadlineExceeded {
			return map[string]any{"status": "check_timed_out"}
		}
		// Fall through to check job status once in case the job finished before events closed.
	}

	var job struct {
		ID     string `json:"id"`
		Status string `json:"status"`
		Result struct {
			Details map[string]any `json:"details"`
		} `json:"result"`
	}
	if herr := s.readUpstreamJSONWithSnapshot(checkCtx, ws, "/v1/jobs/"+jobID, "", &job); herr != nil {
		if checkCtx.Err() == context.DeadlineExceeded {
			return map[string]any{"status": "check_timed_out"}
		}
		return map[string]any{"status": "check_failed"}
	}
	if job.Status != "succeeded" || job.Result.Details == nil {
		return map[string]any{"status": "check_failed"}
	}

	tools := normalizeToolInventoryDetails(job.Result.Details, diagnostics)
	if len(tools) == 0 {
		return map[string]any{"status": "check_failed"}
	}
	out := map[string]any{
		"status": "ok",
		"tools":  tools,
	}
	for _, item := range tools {
		if m, ok := item.(map[string]any); ok && m["name"] == "WGSExtract-cli" {
			if v, ok := m["version"].(string); ok && v != "" {
				out["cliVersion"] = v
			}
			break
		}
	}
	return out
}

func (s *Server) checkNextToolsNative(ctx context.Context, ws workspaceSnapshot, diagnostics bool, onProgress func(toolCheckProgress)) map[string]any {
	checkCtx, cancel := context.WithTimeout(ctx, nextToolsCheckTimeout)
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	mgr := ws.nativeJobs
	preflight := s.preflight
	if mgr == nil || preflight == nil {
		return map[string]any{"status": "runtime_unavailable"}
	}

	if ws.admissionGate != nil {
		select {
		case ws.admissionGate <- struct{}{}:
		case <-checkCtx.Done():
			if errors.Is(checkCtx.Err(), context.DeadlineExceeded) {
				return map[string]any{"status": "check_timed_out"}
			}
			return map[string]any{"status": "check_failed"}
		}
	}
	gateHeld := ws.admissionGate != nil
	releaseGate := func() {
		if gateHeld {
			<-ws.admissionGate
			gateHeld = false
		}
	}
	defer releaseGate()

	if !s.isCurrentWorkspace(ws.generation) {
		return map[string]any{"status": "runtime_unavailable"}
	}

	wsLease, leaseErr := mgr.HoldWorkspace()
	if leaseErr != nil {
		return map[string]any{"status": "check_failed"}
	}
	leaseTransferred := false
	defer func() {
		if !leaseTransferred && wsLease != nil {
			wsLease.Release()
		}
	}()

	pctx := s.buildPreflightContextForWorkspace(ws, true)
	pctx.Network = "off"
	sub, err := preflight.PrepareSubmission(checkCtx, jobs.PrepareRequest{
		Op:      "tools/list",
		Params:  map[string]any{"network": "off"},
		Context: pctx,
	})
	if err != nil {
		if errors.Is(checkCtx.Err(), context.DeadlineExceeded) {
			return map[string]any{"status": "check_timed_out"}
		}
		return map[string]any{"status": "check_rejected"}
	}
	if sub.Op == "" {
		sub.Op = "tools/list"
	}
	if sub.Kind == "" {
		sub.Kind = jobs.KindQuery
	}

	leaseTransferred = true
	snap, err := mgr.Submit(jobs.SubmitRequest{
		Op:                 sub.Op,
		Kind:               sub.Kind,
		Params:             sub.Params,
		WriteFolders:       sub.WriteFolders,
		Origin:             &jobs.JobOrigin{Surface: "automatic"},
		HeldWorkspaceLease: wsLease,
	})
	releaseGate()
	if err != nil {
		return map[string]any{"status": "check_rejected"}
	}

	releaseReader := s.acquireResultReader(ws.generation)
	defer releaseReader()

	if onProgress != nil {
		if jobSub, subErr := mgr.SubscribeJob(snap.ID(), 0); subErr == nil {
			subDone := make(chan struct{})
			go func() {
				defer close(subDone)
				for ev := range jobSub.Events() {
					if progress, ok := parseJobToolProbeProgress(ev); ok {
						onProgress(progress)
					}
				}
			}()
			defer func() {
				jobSub.Unsubscribe()
				<-subDone
			}()
		}
	}

	doneSnap, err := mgr.Wait(checkCtx, snap.ID(), nextToolsCheckTimeout)
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) || errors.Is(checkCtx.Err(), context.DeadlineExceeded) {
			return map[string]any{"status": "check_timed_out"}
		}
		return map[string]any{"status": "check_failed"}
	}
	view := doneSnap.View(jobs.ViewOptions{Full: true})
	if view.Status != jobs.StatusSucceeded || view.Result == nil {
		return map[string]any{"status": "check_failed"}
	}
	details, _ := view.Result["details"].(map[string]any)
	if details == nil {
		return map[string]any{"status": "check_failed"}
	}

	tools := normalizeToolInventoryDetails(details, diagnostics)
	if len(tools) == 0 {
		return map[string]any{"status": "check_failed"}
	}
	out := map[string]any{
		"status": "ok",
		"tools":  tools,
	}
	for _, item := range tools {
		if m, ok := item.(map[string]any); ok && m["name"] == "WGSExtract-cli" {
			if v, ok := m["version"].(string); ok && v != "" {
				out["cliVersion"] = v
			}
			break
		}
	}
	return out
}

func (s *Server) submitDepsListJob(ctx context.Context, ws workspaceSnapshot) (string, string) {
	if ws.admissionGate != nil {
		select {
		case ws.admissionGate <- struct{}{}:
			defer func() { <-ws.admissionGate }()
		case <-ctx.Done():
			if ctx.Err() == context.DeadlineExceeded {
				return "", "check_timed_out"
			}
			return "", "check_failed"
		}
	}
	if !s.isCurrentWorkspace(ws.generation) {
		return "", "runtime_unavailable"
	}

	targetURL := url.URL{
		Scheme: ws.upstream.Scheme,
		Host:   ws.upstream.Host,
		Path:   "/v1/ops/tools/list",
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, targetURL.String(), bytes.NewReader([]byte(`{"network":"off"}`)))
	if err != nil {
		return "", "check_failed"
	}
	req.Header.Set("Authorization", "Bearer "+ws.upstreamToken)
	req.Header.Set("Content-Type", "application/json")

	resp, err := s.upstreamClient.Do(req)
	if err != nil {
		if ctx.Err() == context.DeadlineExceeded {
			return "", "check_timed_out"
		}
		return "", "runtime_unavailable"
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return "", "check_failed"
	}
	if resp.StatusCode != http.StatusAccepted && resp.StatusCode != http.StatusOK {
		return "", "check_rejected"
	}
	var parsed struct {
		ID  string `json:"id"`
		Job struct {
			ID string `json:"id"`
		} `json:"job"`
	}
	if err := json.Unmarshal(body, &parsed); err != nil {
		return "", "check_failed"
	}
	id := parsed.ID
	if id == "" {
		id = parsed.Job.ID
	}
	if id == "" {
		return "", "check_rejected"
	}
	return id, ""
}

func (s *Server) followUpstreamJobEvents(ctx context.Context, ws workspaceSnapshot, jobID string, onProgress func(toolCheckProgress)) error {
	targetURL := url.URL{
		Scheme: ws.upstream.Scheme,
		Host:   ws.upstream.Host,
		Path:   "/v1/jobs/" + jobID + "/events",
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, targetURL.String(), nil)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+ws.upstreamToken)
	resp, err := s.upstreamClient.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4<<10))
		return nil
	}
	if onProgress == nil {
		// Drain the SSE stream until the job reaches a terminal event and the server closes it.
		_, err = io.Copy(io.Discard, resp.Body)
		return err
	}
	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 4096), 64*1024)
	for scanner.Scan() {
		line := scanner.Text()
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		payload := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
		if progress, ok := parseToolProbeProgress([]byte(payload)); ok {
			onProgress(progress)
		}
	}
	return scanner.Err()
}

func normalizeToolInventoryDetails(details map[string]any, diagnostics bool) []any {
	var out []any
	if rawTools, ok := details["tools"].([]any); ok {
		for _, raw := range rawTools {
			if row, ok := normalizeToolEntry(raw, diagnostics, ""); ok {
				out = append(out, row)
			}
		}
		return out
	}
	for _, group := range []string{"mandatory", "optional"} {
		if rows, ok := details[group].([]any); ok {
			for _, raw := range rows {
				if row, ok := normalizeToolEntry(raw, diagnostics, group); ok {
					out = append(out, row)
				}
			}
		}
	}
	if unavail, ok := details["unavailable_on_platform"].([]any); ok {
		for _, raw := range unavail {
			if nameStr, ok := raw.(string); ok {
				if row, ok := normalizeToolEntry(map[string]any{"name": nameStr, "status": "unavailable"}, diagnostics, "optional"); ok {
					out = append(out, row)
				}
			}
		}
	}
	return out
}

func normalizeToolEntry(raw any, diagnostics bool, fallbackGroup string) (map[string]any, bool) {
	row, ok := raw.(map[string]any)
	if !ok || row == nil {
		return nil, false
	}
	nameStr, _ := row["name"].(string)
	if !toolNameRe.MatchString(nameStr) {
		return nil, false
	}
	group, _ := row["group"].(string)
	if group != "mandatory" && group != "optional" {
		group = fallbackGroup
	}
	if group != "mandatory" && group != "optional" {
		return nil, false
	}

	rawVersion, _ := row["version"].(string)
	rawPath, _ := row["path"].(string)
	rawStatus, _ := row["status"].(string)

	status := "missing"
	switch {
	case rawStatus == "unavailable":
		status = "unavailable"
	case strings.HasPrefix(rawVersion, "Error:"):
		status = "blocked"
	case rawPath != "":
		status = "installed"
	}

	entry := map[string]any{
		"name":   nameStr,
		"group":  group,
		"status": status,
	}
	if status == "installed" {
		if ver := extractToolVersion(rawVersion); ver != "" {
			entry["version"] = ver
		}
	}
	if !diagnostics {
		return entry, true
	}

	if isLocalAbsolutePath(rawPath) {
		entry["location"] = rawPath
	}
	if note, ok := row["note"].(string); ok && note != "" {
		entry["note"] = note
	}
	if env, ok := row["environment"].(string); ok && toolEnvNameRe.MatchString(env) {
		entry["environment"] = env
	}
	if rawEnvTools, ok := row["environment_tools"].([]any); ok {
		var envTools []string
		for _, item := range rawEnvTools {
			if s, ok := item.(string); ok && toolNameRe.MatchString(s) {
				envTools = append(envTools, s)
			}
		}
		if len(envTools) > 0 {
			entry["environmentTools"] = envTools
		}
	}
	if dlSize, ok := row["download_size"].(string); ok && dlSize != "" {
		entry["downloadSize"] = dlSize
	}
	entry["canInstall"] = row["can_install"] == true
	entry["canUninstall"] = row["can_uninstall"] == true
	if row["license_acceptance_required"] == true {
		entry["licenseAcceptanceRequired"] = true
	}
	if lic := normalizeToolLicense(row["license"]); lic != nil {
		entry["license"] = lic
	}
	return entry, true
}

func extractToolVersion(raw string) string {
	if raw == "" || strings.HasPrefix(raw, "Error:") {
		return ""
	}
	firstLine, _, _ := strings.Cut(raw, "\n")
	m := toolVersionRe.FindStringSubmatch(firstLine)
	if m == nil {
		return ""
	}
	return m[1]
}

func normalizeToolLicense(raw any) map[string]any {
	m, ok := raw.(map[string]any)
	if !ok || m == nil {
		return nil
	}
	name, _ := m["name"].(string)
	terms, _ := m["terms"].(string)
	rawURL, _ := m["url"].(string)
	if strings.TrimSpace(name) == "" || strings.TrimSpace(terms) == "" || rawURL == "" {
		return nil
	}
	u, err := url.Parse(rawURL)
	if err != nil || strings.ToLower(u.Scheme) != "https" || u.User != nil {
		return nil
	}
	return map[string]any{
		"name":  name,
		"terms": terms,
		"url":   rawURL,
	}
}
