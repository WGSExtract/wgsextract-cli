package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

// A Classic draft cannot be opened through Next or after switching workspaces or modes.
func classicReportScope(snap bundleSnapshot, workspace uint64, mode string) string {
	return fmt.Sprintf("classic\x00%d\x00%d\x00%s\x00%s", snap.generation, workspace, mode, snap.bundleRoot)
}

type classicReportRequest struct {
	Mode         string `json:"mode"`
	LastFailed   bool   `json:"lastFailed"`
	Title        string `json:"title"`
	Description  string `json:"description"`
	LogLines     string `json:"logLines"`
	MaxURLLength string `json:"maxUrlLength"`
}

type classicReportPreview struct {
	ID        string `json:"id"`
	URL       string `json:"url"`
	Local     string `json:"local"`
	Shortened bool   `json:"shortened"`
	LogStatus string `json:"logStatus"`
}

func validClassicReportURL(raw string) bool {
	policy := defaultDesktopExtraPolicy.PrivacyRedaction.ProblemReport
	if len(raw) > policy.MaxURLLength || !strings.HasPrefix(raw, policy.IssuesURL+"?") {
		return false
	}
	u, ok := defaultDesktopExtraPolicy.ValidateProblemReportBaseURL(raw)
	if !ok || u.String() != raw {
		return false
	}
	q, err := url.ParseQuery(u.RawQuery)
	if err != nil || q.Get("template") != policy.Template || q.Get("labels") != strings.Join(policy.Labels, ",") || q.Get("title") == "" || q.Get(policy.DiagnosticsField) == "" {
		return false
	}
	for key, values := range q {
		if len(values) != 1 {
			return false
		}
		switch key {
		case "template", "labels", "title", policy.DiagnosticsField, policy.DescriptionField:
		default:
			return false
		}
	}
	return true
}

func (s *Server) handleClassicProblemReportPreview(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if snap.manifest == nil || snap.manifest.ID != "wgs-extract" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found", Code: "not_found"}, false)
		return
	}
	var body classicReportRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Mode == "" {
		body.Mode = "redacted"
	}
	if body.Mode != "redacted" && body.Mode != "full" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid report mode.", Code: "usage"}, false)
		return
	}
	// Only the daemon selects the result document. Never accept a caller-supplied file or argv.
	var run string
	if paths := s.readLastResultDocPaths(snap.bundleRoot); paths != nil {
		run = paths.Last
		if body.LastFailed {
			run = paths.LastFailed
		}
	}
	unavailable := func() {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "localDiagnosticUnavailable", Code: "diagnostic_unavailable"}, false)
	}
	config, err := s.classicDataSourceConfigPath(snap.bundleRoot, snap.bundleRoot, s.activeWorkspaceDir())
	if err != nil {
		unavailable()
		return
	}
	owner := s.acquireRequestWorkspace(w, false)
	if owner == nil {
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	var jobsDir string
	if ws.nativeJobs != nil {
		jobsDir = ws.nativeJobs.JobsDir()
	}
	input, err := json.Marshal(struct {
		classicReportRequest
		Run     string `json:"run"`
		Config  string `json:"config"`
		JobsDir string `json:"jobsDir"`
	}{body, run, config, jobsDir})
	if err != nil {
		unavailable()
		return
	}
	py := jobs.UnwrapPythonPreflight(s.preflight)
	if py == nil {
		unavailable()
		return
	}
	exe, env, cwd, err := py.ResolvePythonRuntime()
	if err != nil {
		unavailable()
		return
	}
	for _, path := range []string{exe, config, run} {
		if err := runner.CheckOnlineOnlyPath(r.Context(), path, snap.bundleRoot, s.cfg.IsOnlineOnlyPath); err != nil {
			unavailable()
			return
		}
	}
	// A private pipe keeps the report out of command lines, job history and terminal output.
	result, err := s.pm.Run(r.Context(), exe, []string{"-m", "wgsextract_cli.core.issue_report.classic"}, runner.RunOptions{
		Stdin: input, Cwd: cwd, Env: jobs.PythonBridgeEnv(env, exe), Timeout: 30 * time.Second,
		MaxOutputBytes: int(defaultDesktopExtraPolicy.Limits.Queries.MaxJSONBytes),
	})
	if result.StdoutTruncated || (result.ExitCode != nil && *result.ExitCode == 65) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Code: "report_too_large", Message: "Report exceeds the local preview size."}, false)
		return
	}
	if result.ExitCode != nil && *result.ExitCode != 0 && strings.Contains(result.Stderr, "No module named") && strings.Contains(result.Stderr, "wgsextract_cli.core.issue_report.classic") {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "report_update_required", Message: "Update WGS Extract to preview this report."}, false)
		return
	}
	var draft classicReportPreview
	if err != nil || result.ExitCode == nil || *result.ExitCode != 0 || !s.isCurrentWorkspace(ws.generation) {
		unavailable()
		return
	}
	if json.Unmarshal([]byte(result.Stdout), &draft) != nil || draft.Local == "" || !validClassicReportURL(draft.URL) {
		unavailable()
		return
	}
	draft.ID = s.problemReportDrafts.put(draft.URL, classicReportScope(snap, ws.generation, body.Mode))
	writeJSON(w, http.StatusOK, draft)
}
