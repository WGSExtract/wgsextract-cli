package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const dataCatalogRefreshTimeout = 15 * time.Second

type dataCatalogRefreshResponse struct {
	Status         string `json:"status"`
	CatalogVersion string `json:"catalogVersion,omitempty"`
	Path           string `json:"path,omitempty"`
	Error          string `json:"error,omitempty"`
}

func (s *Server) catalogRefreshMode(w http.ResponseWriter) (string, bool) {
	settings := s.policyNetworkSettings()
	mode := defaultDesktopExtraPolicy.EffectiveNetworkMode(settings)
	if err := defaultDesktopExtraPolicy.RequireNetworkActivity(settings, policy.NetworkActivityStartupUpdate); err != nil {
		status := "disabled"
		if !errors.Is(err, policy.ErrNetworkActivityDenied) || mode == policy.NetworkModeOff {
			status = "offline"
		}
		writeJSON(w, http.StatusOK, dataCatalogRefreshResponse{
			Status: status,
			Error:  err.Error(),
		})
		return "", false
	}
	return string(mode), true
}

func (s *Server) handleDataCatalogRefresh(w http.ResponseWriter, r *http.Request, _ requestAuthInfo) {
	if _, ok := s.catalogRefreshMode(w); !ok {
		return
	}

	rt := s.detectWorkingCLIRuntime(r.Context())
	if !rt.Ready || rt.PythonPath == "" {
		writeJSON(w, http.StatusOK, dataCatalogRefreshResponse{
			Status: "unavailable",
			Error:  "CLI runtime is unavailable.",
		})
		return
	}

	mode, ok := s.catalogRefreshMode(w)
	if !ok {
		return
	}
	args := []string{
		"-m", "wgsextract_cli.core.data_catalog",
		"--allow-update-checks",
		"--network", mode,
	}
	runCtx, cancel := context.WithTimeout(r.Context(), dataCatalogRefreshTimeout)
	defer cancel()

	res, err := s.pm.Run(runCtx, rt.PythonPath, args, runner.RunOptions{
		Env: jobs.PythonBridgeEnv(os.Environ(), rt.PythonPath),
	})
	if err != nil {
		writeJSON(w, http.StatusOK, dataCatalogRefreshResponse{
			Status: "error",
			Error:  err.Error(),
		})
		return
	}

	var parsed dataCatalogRefreshResponse
	if jerr := json.Unmarshal([]byte(strings.TrimSpace(res.Stdout)), &parsed); jerr != nil || parsed.Status == "" {
		writeJSON(w, http.StatusOK, dataCatalogRefreshResponse{
			Status: "error",
			Error:  "Could not parse data catalog refresh result.",
		})
		return
	}
	if parsed.Status == "updated" {
		s.invalidateReferencesCache()
	}
	writeJSON(w, http.StatusOK, parsed)
}
