//go:build !windows

package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func TestFreshDesktopLibraryHasNoMissingDefault(t *testing.T) {
	for _, mode := range []string{"bundled", "implicit-workspace", "relative-workspace"} {
		t.Run(mode, func(t *testing.T) { checkFreshDesktopLibrary(t, mode) })
	}
}

func checkFreshDesktopLibrary(t *testing.T, mode string) {
	t.Helper()
	home, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"HOME", "USERPROFILE", "CFFIXED_USER_HOME"} {
		t.Setenv(key, home)
	}
	t.Setenv("LOCALAPPDATA", filepath.Join(home, "local-data"))
	t.Setenv("XDG_DATA_HOME", filepath.Join(home, "data"))
	t.Setenv("XDG_STATE_HOME", filepath.Join(home, "state"))
	t.Setenv("WGSEXTRACT_GUI_APP_DATA_NAME", "fresh-library-test")
	portFile := filepath.Join(home, "port")
	t.Setenv("GFC_PORT_FILE", portFile)
	token := strings.Repeat("f", 32)
	t.Setenv("GFC_API_TOKEN", token)
	bundle, err := filepath.Abs("../../../gui/examples/WGSExtract")
	if err != nil {
		t.Fatal(err)
	}
	workspace := filepath.Join(home, "workspace")
	if mode == "implicit-workspace" {
		workspace = filepath.Join(home, "wgs-extract")
	}
	bootstrap := exec.Command("sh", filepath.Join(bundle, "scripts/posix/bootstrap-wgsextract-config.sh"))
	bootstrap.Env = append(os.Environ(), "WGSEXTRACT_GUI_USERS_WORKSPACE="+workspace, "WGSEXTRACT_GUI_BUNDLE_WORKSPACE="+filepath.Join(home, "bundle-workspace"))
	data, err := bootstrap.Output()
	if err != nil {
		t.Fatal(err)
	}
	var config struct{ Path, Contents string }
	if err := json.Unmarshal(data, &config); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Dir(config.Path), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(config.Path, []byte(config.Contents), 0600); err != nil {
		t.Fatal(err)
	}
	args := []string{"--host", "127.0.0.1", "--port", "0", "--native-library", "--prewarm-python=false", "--app-support-dir", filepath.Join(home, "support")}
	switch mode {
	case "bundled":
		args = append(args, "--bundle", bundle, "--workspace-dir", workspace)
	case "relative-workspace":
		cwd, err := os.Getwd()
		if err != nil {
			t.Fatal(err)
		}
		relative, err := filepath.Rel(cwd, workspace)
		if err != nil {
			t.Fatal(err)
		}
		args = append(args, "--workspace-dir", relative)
	}
	done := make(chan error, 1)
	go func() { done <- runServe(args) }()
	client := &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}}
	var port int
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		select {
		case err := <-done:
			t.Fatalf("startup failed: %v", err)
		default:
		}
		raw, _ := os.ReadFile(portFile)
		port, _ = strconv.Atoi(strings.TrimSpace(string(raw)))
		if port > 0 {
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	if port == 0 {
		t.Fatal("no readiness port")
	}
	t.Cleanup(func() {
		req, _ := http.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d/api/shutdown", port), strings.NewReader("{}"))
		req.Header.Set(auth.APITokenHeader, token)
		req.Header.Set("Content-Type", "application/json")
		if resp, err := client.Do(req); err == nil {
			_, _ = io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
		} else {
			t.Error(err)
		}
		select {
		case err := <-done:
			if err != nil {
				t.Error(err)
			}
		case <-time.After(5 * time.Second):
			t.Error("server did not stop")
		}
	})
	req, _ := http.NewRequest(http.MethodGet, fmt.Sprintf("http://127.0.0.1:%d/v1/library?include_unlisted=1", port), nil)
	req.Header.Set(auth.APITokenHeader, token)
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var body map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&body); err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != 200 || body["root_diagnostics"] != nil {
		t.Fatalf("fresh library: status=%d body=%v", resp.StatusCode, body)
	}
	if _, err := os.Stat(filepath.Join(workspace, "config.toml")); err != nil {
		t.Fatalf("bootstrap did not run: %v", err)
	}
	if _, err := os.Stat(filepath.Join(workspace, "mygenomes")); !os.IsNotExist(err) {
		t.Fatalf("default folder should remain uncreated: %v", err)
	}
}
