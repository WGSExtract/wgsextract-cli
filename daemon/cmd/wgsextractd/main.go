package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/hts"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobserver"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/server"
)

type multiStringFlag []string

func (m *multiStringFlag) String() string {
	return strings.Join(*m, ",")
}

func (m *multiStringFlag) Set(value string) error {
	if trimmed := strings.TrimSpace(value); trimmed != "" {
		*m = append(*m, trimmed)
	}
	return nil
}

func readAllowedPathsFromConfig(configPath string) []string {
	if configPath == "" {
		return []string{}
	}
	raw, err := os.ReadFile(configPath)
	if err != nil {
		return []string{}
	}
	var doc map[string]any
	if err := toml.Unmarshal(raw, &doc); err != nil || doc == nil {
		return []string{}
	}
	val, ok := doc["server_allowed_paths"]
	if !ok || val == nil {
		return []string{}
	}
	switch typed := val.(type) {
	case string:
		if trimmed := strings.TrimSpace(typed); trimmed != "" {
			return []string{trimmed}
		}
		return []string{}
	case []any:
		out := make([]string, 0, len(typed))
		for _, item := range typed {
			if s, ok := item.(string); ok {
				if trimmed := strings.TrimSpace(s); trimmed != "" {
					out = append(out, trimmed)
				}
			}
		}
		return out
	default:
		return []string{}
	}
}

func main() {
	if len(os.Args) > 1 {
		switch os.Args[1] {
		case "probe-dataless":
			os.Exit(runProbeDataless())
		case "sniff":
			os.Exit(runSniff(os.Args[2:]))
		}
	}
	if err := runServe(os.Args[1:]); err != nil {
		fmt.Fprintf(os.Stderr, "wgsextractd: %v\n", err)
		os.Exit(1)
	}
}

func runProbeDataless() int {
	res, err := dataless.Probe()
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(res)
	if err != nil {
		fmt.Fprintf(os.Stderr, "probe-dataless error: %v\n", err)
		return 1
	}
	return 0
}

func runSniff(paths []string) int {
	if len(paths) == 0 {
		fmt.Fprintln(os.Stderr, "usage: wgsextractd sniff <path> [path...]")
		return 2
	}
	type sniffOut struct {
		Path  string          `json:"path"`
		Info  *hts.HeaderInfo `json:"info,omitempty"`
		Error string          `json:"error,omitempty"`
	}
	results := make([]sniffOut, 0, len(paths))
	exitCode := 0
	for _, p := range paths {
		info, err := hts.SniffFile(p)
		if err != nil {
			results = append(results, sniffOut{Path: p, Error: err.Error()})
			exitCode = 1
			continue
		}
		results = append(results, sniffOut{Path: p, Info: info})
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(results)
	return exitCode
}

func takeAPITokenFromEnv() (token string, injectedByLauncher bool, err error) {
	provided := strings.TrimSpace(os.Getenv("GFC_API_TOKEN"))
	_ = os.Unsetenv("GFC_API_TOKEN")
	if provided == "" {
		tok, genErr := auth.GenerateAPIToken()
		return tok, false, genErr
	}
	if err := auth.ValidateAPITokenFormat(provided); err != nil {
		return "", false, err
	}
	return provided, true, nil
}

func takeUpstreamTokenFromEnv() string {
	tok := strings.TrimSpace(os.Getenv("GFC_UPSTREAM_TOKEN"))
	_ = os.Unsetenv("GFC_UPSTREAM_TOKEN")
	return tok
}

func runServe(args []string) error {
	fs := flag.NewFlagSet("wgsextractd", flag.ContinueOnError)
	host := fs.String("host", "127.0.0.1", "desktop loopback listen host")
	port := fs.Int("port", 0, "desktop listen port (0 for OS-assigned)")
	nextDir := fs.String("next-dir", "", "directory containing built /next/ SPA assets")
	classicWebDir := fs.String("classic-web-dir", "", "directory containing Classic UI index.html and styles.css")
	classicDistDir := fs.String("classic-dist-dir", "", "directory containing Classic UI built client assets")
	uiOverride := fs.String("ui", "", "UI preference override (next or classic)")
	upstreamRaw := fs.String("upstream", "", "numeric-loopback upstream Python job-server base URL for /v1/* proxy")
	configFile := fs.String("config-file", "", "path to config.toml for persistent remote access settings")
	sessionsFile := fs.String("sessions-file", "", "path to remote-sessions.json for persistent sessions")
	remoteBind := fs.String("remote-bind", "", "optional comma-separated bind addresses for the remote listener")
	pickerPortFlag := fs.Int("picker-port", 0, "Tauri native picker loopback port (overrides GFC_NATIVE_PICKER_PORT)")
	bundleRoot := fs.String("bundle", "", "bundle root directory (accepted for Tauri launch CLI compatibility)")
	workspaceDir := fs.String("workspace-dir", "", "user WGS Extract workspace directory containing config.toml")
	appSupportDir := fs.String("app-support-dir", "", "application support directory for storage summaries")
	appSettingsFile := fs.String("app-settings-file", "", "JSON file storing UI preference and network settings")
	viewerFiles := fs.Bool("viewer-files", false, "enable confined /v1/viewer-file byte-range serving")
	manageJobServer := fs.Bool("manage-job-server", false, "spawn and manage the bundle manifest's Python job server lifecycle")
	resourcesDir := fs.String("resources-dir", "", "optional directory containing BuiltinStrings/ and BuiltinIconMap/")
	nativeJobs := fs.Bool("native-jobs", false, "enable Phase 2 native Go job manager, SSE hub, and operation preflight routes")
	jobsDirFlag := fs.String("jobs-dir", "", "directory storing persistent wgsextract.job/1 records and logs for --native-jobs")
	nativeLibraryFlag := fs.Bool("native-library", false, "enable Phase 3 native Go library scanner, mutations, verified output deletion, browse, and disks routes")
	myGenomesDirFlag := fs.String("mygenomes-dir", "", "My Genomes root directory for --native-library")
	libraryRegistryFlag := fs.String("library-registry", "", "path to library.json for --native-library")
	mcpEnabled := fs.Bool("mcp", false, "enable native Go MCP Streamable HTTP JSON-RPC endpoint at /mcp")
	mcpAllowJobs := fs.Bool("mcp-allow-jobs", false, "allow mutating job tools and cancel_job over /mcp")
	mcpDiscoveryFile := fs.String("mcp-discovery-file", "", "optional path to write per-launch MCP URL and bearer token JSON (mode 0600)")
	allowDestructive := fs.Bool("allow-destructive", false, "allow destructive operations in native ops and MCP modes")
	pythonBin := fs.String("python", "", "Python executable path for worker.py and preflight delegation (defaults to python3)")
	var allowedFlags multiStringFlag
	fs.Var(&allowedFlags, "allow", "allowed path root for native jobs, preflight, and MCP (repeatable)")
	if err := fs.Parse(args); err != nil {
		return err
	}

	apiToken, injectedByLauncher, err := takeAPITokenFromEnv()
	if err != nil {
		return err
	}
	upstreamToken := takeUpstreamTokenFromEnv()

	var upstreamURL *url.URL
	if *upstreamRaw != "" {
		u, err := url.Parse(*upstreamRaw)
		if err != nil {
			return fmt.Errorf("invalid --upstream URL: %w", err)
		}
		validated, err := server.ValidateLocalJobServerURL(u)
		if err != nil {
			return fmt.Errorf("invalid --upstream URL: %w", err)
		}
		upstreamURL = validated
	}

	pickerPort := *pickerPortFlag
	if pickerPort == 0 {
		if raw := os.Getenv("GFC_NATIVE_PICKER_PORT"); raw != "" {
			if parsed, err := strconv.Atoi(raw); err == nil && parsed > 0 {
				pickerPort = parsed
			}
		}
	}

	var remoteBindHosts []string
	if *remoteBind != "" {
		for _, part := range strings.Split(*remoteBind, ",") {
			if trimmed := strings.TrimSpace(part); trimmed != "" {
				remoteBindHosts = append(remoteBindHosts, trimmed)
			}
		}
	}

	shutdownCh := make(chan struct{}, 1)
	triggerShutdown := func() {
		select {
		case shutdownCh <- struct{}{}:
		default:
		}
	}

	pm := runner.NewProcessManager(runner.ProcessManagerOptions{})
	var (
		jobMgr        *jobserver.Manager
		srvOwnsJobMgr bool
		srvPtr        atomic.Pointer[server.Server]
	)
	defer func() {
		if jobMgr != nil && !srvOwnsJobMgr {
			_ = jobMgr.Close(context.Background())
		}
	}()

	if *manageJobServer && upstreamURL == nil && *bundleRoot != "" {
		manifest, merr := runner.LoadManifestFromRoot(*bundleRoot)
		if merr != nil {
			return fmt.Errorf("load bundle manifest for managed job server: %w", merr)
		}
		if manifest.JobServer != nil && manifest.JobServer.Command.Executable != "" {
			initialCfgPath := *configFile
			if initialCfgPath == "" && *workspaceDir != "" {
				initialCfgPath = filepath.Join(*workspaceDir, "config.toml")
			}
			startupTimeout := time.Duration(manifest.JobServer.StartupTimeoutSeconds * float64(time.Second))
			jobMgr = jobserver.NewManager(jobserver.Options{
				Spec: jobserver.Spec{
					Command:        manifest.JobServer.Command,
					StartupTimeout: startupTimeout,
				},
				BundleRoot:     *bundleRoot,
				UsersWorkspace: *workspaceDir,
				AppDataDir:     *appSupportDir,
				ProcessManager: pm,
				ReadAllowRemovals: func(_ context.Context) (bool, error) {
					cfgPath := initialCfgPath
					if activeSrv := srvPtr.Load(); activeSrv != nil {
						if p := activeSrv.ActiveConfigFilePath(); p != "" {
							cfgPath = p
						}
					}
					return jobserver.ReadAllowRemovalsFromConfig(cfgPath)
				},
			})
			startCtx, startCancel := context.WithTimeout(context.Background(), 60*time.Second)
			addr, serr := jobMgr.EnsureStarted(startCtx)
			startCancel()
			if serr != nil {
				// Keep the desktop and setup routes available on a fresh install so Setup
				// can install the runtime and start/retry the managed job server afterward.
				fmt.Fprintf(os.Stderr, "wgsextractd: managed job server not yet ready (setup may be required): %v\n", serr)
			} else if addr != nil {
				upstreamURL = addr.BaseURL
				upstreamToken = addr.Token
			}
		}
	}

	var (
		nativeJobMgr       *jobs.Manager
		nativeLibrarySvc   *library.Service
		mcpJobMgr          *jobs.Manager
		mcpToken           string
		preflightEvaluator jobs.PreflightEvaluator
		nativeAllowed      []string
	)
	resolvedJobsDir := strings.TrimSpace(*jobsDirFlag)
	if resolvedJobsDir == "" {
		if *workspaceDir != "" {
			resolvedJobsDir = filepath.Join(*workspaceDir, "server", "jobs")
		} else if *appSupportDir != "" {
			resolvedJobsDir = filepath.Join(*appSupportDir, "server", "jobs")
		}
	}

	effectiveCfgPath := *configFile
	if effectiveCfgPath == "" && *workspaceDir != "" {
		effectiveCfgPath = filepath.Join(*workspaceDir, "config.toml")
	}

	if *nativeJobs && resolvedJobsDir == "" {
		return errors.New("--native-jobs requires --jobs-dir, --workspace-dir, or --app-support-dir")
	}

	if *nativeJobs || *mcpEnabled || *nativeLibraryFlag {
		cfgAllowed := readAllowedPathsFromConfig(effectiveCfgPath)
		if err := jobs.ValidateAllowedRoots(allowedFlags); err != nil {
			return fmt.Errorf("invalid --allow root: %w", err)
		}
		if err := jobs.ValidateAllowedRoots(cfgAllowed); err != nil {
			return fmt.Errorf("invalid server_allowed_paths in config: %w", err)
		}
		if len(allowedFlags) > 0 {
			nativeAllowed = append([]string{}, allowedFlags...)
		} else {
			// Fail closed with non-nil empty []string{} when no allowed paths are configured.
			nativeAllowed = cfgAllowed
		}
	}

	if *nativeLibraryFlag {
		regPath := strings.TrimSpace(*libraryRegistryFlag)
		if regPath == "" {
			if *workspaceDir != "" {
				regPath = filepath.Join(*workspaceDir, "server", "library.json")
			} else if *appSupportDir != "" {
				regPath = filepath.Join(*appSupportDir, "server", "library.json")
			}
		}
		if regPath == "" {
			return errors.New("--native-library requires --library-registry, --workspace-dir, or --app-support-dir")
		}
		mgDir := strings.TrimSpace(*myGenomesDirFlag)
		if mgDir == "" {
			mgDir = readStringFromConfig(effectiveCfgPath, "mygenomes_library")
		}
		if mgDir != "" {
			if err := jobs.ValidateAllowedRoots([]string{mgDir}); err != nil {
				return fmt.Errorf("invalid --mygenomes-dir / mygenomes_library: %w", err)
			}
		}
		nativeLibrarySvc = library.NewService(library.Options{
			AllowedRoots:     nativeAllowed,
			MyGenomesRoot:    mgDir,
			RegistryPath:     regPath,
			AllowDestructive: *allowDestructive,
		})
	}

	if *nativeJobs || *mcpEnabled {
		pyExec := strings.TrimSpace(*pythonBin)
		preflightEvaluator = &jobs.PythonPreflightEvaluator{
			Executable: pyExec,
		}
		var spawner jobs.WorkerSpawner
		if pyExec != "" {
			spawner = &jobs.ExecWorkerSpawner{
				Executable: pyExec,
				Args:       []string{"-m", "wgsextract_cli.server.worker"},
			}
		}

		if *nativeJobs {
			mgr, merr := jobs.NewManager(jobs.ManagerOptions{
				JobsDir:    resolvedJobsDir,
				ConfigPath: effectiveCfgPath,
				Allowed:    nativeAllowed,
				Spawner:    spawner,
			})
			if merr != nil {
				return fmt.Errorf("init native job manager: %w", merr)
			}
			nativeJobMgr = mgr
			defer func() {
				closeCtx, closeCancel := context.WithTimeout(context.Background(), 5*time.Second)
				_ = nativeJobMgr.Close(closeCtx)
				closeCancel()
			}()
		}

		if *mcpEnabled {
			var tokErr error
			mcpToken, tokErr = auth.GenerateAPIToken()
			if tokErr != nil {
				return fmt.Errorf("generate MCP token: %w", tokErr)
			}
			mcpTempDir, derr := os.MkdirTemp("", "wgsextract-mcp-*")
			if derr != nil {
				return fmt.Errorf("create ephemeral MCP jobs dir: %w", derr)
			}
			_ = os.Chmod(mcpTempDir, 0o700)
			var mcpCard *bool
			if !*mcpAllowJobs {
				f := false
				mcpCard = &f
			}
			mgr, merr := jobs.NewManager(jobs.ManagerOptions{
				JobsDir:    mcpTempDir,
				ConfigPath: effectiveCfgPath,
				Allowed:    nativeAllowed,
				Card:       mcpCard,
				Spawner:    spawner,
			})
			if merr != nil {
				_ = os.RemoveAll(mcpTempDir)
				return fmt.Errorf("init ephemeral MCP job manager: %w", merr)
			}
			mcpJobMgr = mgr
			defer func() {
				closeCtx, closeCancel := context.WithTimeout(context.Background(), 5*time.Second)
				_ = mcpJobMgr.Close(closeCtx)
				closeCancel()
				_ = os.RemoveAll(mcpTempDir)
			}()
		}
	}

	srv, err := server.New(server.Config{
		APIToken:                   apiToken,
		APITokenInjectedByLauncher: injectedByLauncher,
		NextDistDir:                *nextDir,
		ClassicWebDir:              *classicWebDir,
		ClassicDistDir:             *classicDistDir,
		UIOverride:                 *uiOverride,
		UpstreamURL:                upstreamURL,
		UpstreamToken:              upstreamToken,
		NativePickerPort:           pickerPort,
		ConfigFilePath:             *configFile,
		SessionsFilePath:           *sessionsFile,
		WildcardHost:               *host == "0.0.0.0" || *host == "::",
		RemoteBindHosts:            remoteBindHosts,
		OnShutdown:                 triggerShutdown,
		ViewerFilesEnabled:         *viewerFiles,
		WorkspaceDir:               *workspaceDir,
		BundleRoot:                 *bundleRoot,
		AppSupportDir:              *appSupportDir,
		AppSettingsFilePath:        *appSettingsFile,
		RepoResourcesDir:           *resourcesDir,
		ProcessManager:             pm,
		JobServerManager:           jobMgr,
		ManageJobServer:            *manageJobServer,
		NativeJobManager:           nativeJobMgr,
		NativeLibrary:              nativeLibrarySvc,
		MCPJobManager:              mcpJobMgr,
		PreflightEvaluator:         preflightEvaluator,
		PreflightAllowed:           nativeAllowed,
		AllowDestructive:           *allowDestructive,
		MCPEnabled:                 *mcpEnabled,
		MCPAllowJobs:               *mcpAllowJobs,
		MCPToken:                   mcpToken,
	})
	if err != nil {
		return err
	}
	srvOwnsJobMgr = true
	srvPtr.Store(srv)
	defer srv.Close()

	addr := net.JoinHostPort(*host, strconv.Itoa(*port))
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return fmt.Errorf("listen %s: %w", addr, err)
	}
	defer ln.Close()

	boundPort := ln.Addr().(*net.TCPAddr).Port
	srv.SetListenPort(boundPort)

	if *configFile != "" {
		if _, err := srv.SyncRemoteListenerFromConfig(); err != nil {
			fmt.Fprintf(os.Stderr, "wgsextractd: remote listener sync warning: %v\n", err)
		}
	}

	if *mcpEnabled && strings.TrimSpace(*mcpDiscoveryFile) != "" {
		discPath := strings.TrimSpace(*mcpDiscoveryFile)
		if err := writeMCPDiscoveryAtomic(discPath, fmt.Sprintf("http://127.0.0.1:%d/mcp", boundPort), srv.MCPToken()); err != nil {
			return fmt.Errorf("write --mcp-discovery-file: %w", err)
		}
		defer func() { _ = os.Remove(discPath) }()
	}

	if portFile := os.Getenv("GFC_PORT_FILE"); portFile != "" {
		if err := writePortFileAtomic(portFile, boundPort); err != nil {
			return fmt.Errorf("write GFC_PORT_FILE: %w", err)
		}
	}

	httpSrv := &http.Server{
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}

	errCh := make(chan error, 1)
	go func() {
		if err := httpSrv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- err
		}
		close(errCh)
	}()

	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	defer signal.Stop(sigCh)

	select {
	case err := <-errCh:
		return err
	case <-sigCh:
	case <-shutdownCh:
	}

	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	return httpSrv.Shutdown(ctx)
}

func readStringFromConfig(configPath, key string) string {
	if configPath == "" || key == "" {
		return ""
	}
	raw, err := os.ReadFile(configPath)
	if err != nil {
		return ""
	}
	var doc map[string]any
	if err := toml.Unmarshal(raw, &doc); err != nil || doc == nil {
		return ""
	}
	if v, ok := doc[key].(string); ok {
		return strings.TrimSpace(v)
	}
	return ""
}

func writePortFileAtomic(dest string, port int) error {
	dir := filepath.Dir(dest)
	tmp, err := os.CreateTemp(dir, ".wgsextractd-port-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	if _, err := fmt.Fprintf(tmp, "%d\n", port); err != nil {
		_ = tmp.Close()
		_ = os.Remove(tmpName)
		return err
	}
	if err := tmp.Close(); err != nil {
		_ = os.Remove(tmpName)
		return err
	}
	return os.Rename(tmpName, dest)
}

func writeMCPDiscoveryAtomic(dest, mcpURL, token string) error {
	dir := filepath.Dir(dest)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	payload, err := json.Marshal(map[string]any{
		"url":   mcpURL,
		"token": token,
		"pid":   os.Getpid(),
	})
	if err != nil {
		return err
	}
	payload = append(payload, '\n')
	tmp, err := os.CreateTemp(dir, ".wgsextractd-mcp-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	_ = tmp.Chmod(0o600)
	if _, err := tmp.Write(payload); err != nil {
		_ = tmp.Close()
		_ = os.Remove(tmpName)
		return err
	}
	if err := tmp.Close(); err != nil {
		_ = os.Remove(tmpName)
		return err
	}
	return os.Rename(tmpName, dest)
}
