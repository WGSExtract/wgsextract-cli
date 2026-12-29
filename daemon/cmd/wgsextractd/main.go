package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"runtime/debug"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/hts"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/netcost"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/server"
)

type multiStringFlag []string

func (m *multiStringFlag) String() string {
	return strings.Join(*m, ",")
}

func (m *multiStringFlag) Set(value string) error {
	if value == "" {
		return errors.New("path flag value must not be empty")
	}
	*m = append(*m, value)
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
		if typed != "" {
			return []string{typed}
		}
		return []string{}
	case []any:
		out := make([]string, 0, len(typed))
		for _, item := range typed {
			if s, ok := item.(string); ok && s != "" {
				out = append(out, s)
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
		case "disk-usage":
			if err := runDiskUsage(os.Stdin, os.Stdout); err != nil {
				fmt.Fprintf(os.Stderr, "wgsextractd disk-usage: %v\n", err)
				os.Exit(1)
			}
			return
		case "probe-dataless":
			os.Exit(runProbeDataless())
		case "sniff":
			os.Exit(runSniff(os.Args[2:]))
		case "validate-bundle":
			os.Exit(runValidateBundle(os.Args[2:]))
		case "uninstall-bundle":
			os.Exit(runUninstallBundle(os.Args[2:]))
		case "test-bundle":
			os.Exit(runTestBundle(os.Args[2:]))
		}
	}
	if err := runServe(os.Args[1:]); err != nil {
		fmt.Fprintf(os.Stderr, "wgsextractd: %v\n", err)
		os.Exit(serveExitCode(err))
	}
}

// Exit codes the desktop shell recognizes (gui/app/web/packagers/tauri/src/saved_data.rs):
// it explains the problem and still offers Uninstall.
const (
	exitNewerData        = 3
	exitUnreadableMarker = 4
)

func serveExitCode(err error) int {
	switch {
	case errors.Is(err, jobs.ErrNewerData):
		return exitNewerData
	case errors.Is(err, jobs.ErrUnreadableMarker):
		return exitUnreadableMarker
	}
	return 1
}

func runValidateBundle(args []string) int {
	const usage = "Usage: wgsextractd validate-bundle [--quiet] <bundle>..."
	quiet := false
	var bundles []string
	for _, arg := range args {
		if arg == "--quiet" {
			quiet = true
			continue
		}
		if strings.HasPrefix(arg, "--") {
			fmt.Fprintln(os.Stderr, usage)
			return 2
		}
		bundles = append(bundles, arg)
	}
	if len(bundles) == 0 {
		fmt.Fprintln(os.Stderr, usage)
		return 2
	}
	failures := 0
	for _, b := range bundles {
		manifest, err := runner.ValidateBundle(context.Background(), b)
		if err != nil {
			failures++
			fmt.Fprintf(os.Stderr, "FAIL %s: %v\n", b, err)
			continue
		}
		if !quiet {
			fmt.Printf("OK   %s (%s)\n", b, manifest.ID)
		}
	}
	if failures > 0 {
		return 1
	}
	return 0
}

func runUninstallBundle(args []string) int {
	opts, err := runner.ParseUninstallArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "Uninstall failed: %v\n", err)
		return 1
	}
	opts.Stdout = os.Stdout
	opts.Stderr = os.Stderr
	code, err := runner.RunBundleUninstall(context.Background(), opts)
	if err != nil {
		fmt.Fprintf(os.Stderr, "Uninstall failed: %v\n", err)
		return 1
	}
	return code
}

func runTestBundle(args []string) int {
	ctx := context.Background()
	// Without --workspace this runs in the bundle's real workspace.
	return runner.RunBundleTestCLI(ctx, args, os.Stdout, os.Stderr, func(folders ...string) error {
		return jobs.RefuseNewerData(ctx, folders...)
	})
}

func runProbeDataless() int {
	res, err := dataless.Probe()
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	if encodeErr := enc.Encode(res); encodeErr != nil {
		fmt.Fprintf(os.Stderr, "probe-dataless output error: %v\n", encodeErr)
		return 1
	}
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
	if err := enc.Encode(results); err != nil {
		fmt.Fprintf(os.Stderr, "sniff output error: %v\n", err)
		return 1
	}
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

func runServe(args []string) error {
	runner.LeaveAppImageEnvironment()
	fs := flag.NewFlagSet("wgsextractd", flag.ContinueOnError)
	host := fs.String("host", "127.0.0.1", "desktop loopback listen host")
	port := fs.Int("port", 0, "desktop listen port (0 for OS-assigned)")
	nextDir := fs.String("next-dir", "", "directory containing built /next/ SPA assets")
	classicWebDir := fs.String("classic-web-dir", "", "directory containing Classic UI index.html and styles.css")
	classicDistDir := fs.String("classic-dist-dir", "", "directory containing Classic UI built client assets")
	uiOverride := fs.String("ui", "", "UI preference override (next or classic)")
	configFile := fs.String("config-file", "", "path to config.toml for persistent remote access settings")
	sessionsFile := fs.String("sessions-file", "", "path to remote-sessions.json for persistent sessions")
	remoteBind := fs.String("remote-bind", "", "optional comma-separated bind addresses for the remote listener")
	pickerPortFlag := fs.Int("picker-port", 0, "Tauri native picker loopback port (overrides GFC_NATIVE_PICKER_PORT)")
	bundleRoot := fs.String("bundle", "", "bundle root directory (accepted for Tauri launch CLI compatibility)")
	workspaceDir := fs.String("workspace-dir", "", "user WGS Extract workspace directory containing config.toml")
	appSupportDir := fs.String("app-support-dir", "", "application support directory for storage summaries")
	appSettingsFile := fs.String("app-settings-file", "", "JSON file storing UI preference and network settings")
	viewerFiles := fs.Bool("viewer-files", false, "enable confined /v1/viewer-file byte-range serving")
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
	allowReferenceRemoval := fs.Bool("allow-reference-removal", false, "allow authenticated catalog reference removal (ref/remove with token) on loopback HTTP")
	networkFlag := fs.String("network", "", "optional listener network policy cap ('off', 'low', or 'full')")
	pythonBin := fs.String("python", "", "Python executable path for worker.py and preflight delegation (defaults to python3)")
	prewarmPython := fs.Bool("prewarm-python", true, "prewarm one persistent Python preflight worker in the background once the listener is up")
	cliOnly := fs.Bool("cli-only", false, "restrict listener to CLI /v1 and/or /mcp protocol with Bearer auth, disabling desktop /api/* and remote listener")
	watchParentStdin := fs.Bool("watch-parent-stdin", false, "shut down cleanly when stdin reaches EOF (parent launcher exit)")
	maxJobsFlag := fs.Int("max-jobs", 0, "maximum concurrent analysis jobs for native job manager (0 for default)")
	maxDownloadsFlag := fs.Int("max-downloads", 0, "maximum concurrent download jobs for native job manager (0 for default)")
	historyMinJobsFlag := fs.Int("job-history-min-jobs", -1, "minimum finished jobs protected from startup/runtime history pruning (-1 for default)")
	historyMaxBytesFlag := fs.Int64("job-history-max-bytes", -1, "maximum total bytes for persistent job history (-1 for default)")
	cardFlag := fs.String("card", "", "default result-card setting for jobs ('true', 'false', or empty for config default)")
	workingCopyOverridesFlag := fs.String("working-copy-overrides", "", "optional JSON object of working-copy policy overrides forwarded to preflight and workers")
	var allowedFlags multiStringFlag
	fs.Var(&allowedFlags, "allow", "allowed path root for native jobs, preflight, and MCP (repeatable)")
	var browseAllowedFlags multiStringFlag
	fs.Var(&browseAllowedFlags, "browse-allow", "allowed path root for /v1/browse and genome selection (repeatable)")
	if err := fs.Parse(args); err != nil {
		return err
	}

	if *maxJobsFlag < 0 {
		return fmt.Errorf("--max-jobs must be >= 0, got %d", *maxJobsFlag)
	}
	if *maxDownloadsFlag < 0 {
		return fmt.Errorf("--max-downloads must be >= 0, got %d", *maxDownloadsFlag)
	}
	if *historyMinJobsFlag < -1 {
		return fmt.Errorf("--job-history-min-jobs must be >= 0, got %d", *historyMinJobsFlag)
	}
	if *historyMaxBytesFlag < -1 {
		return fmt.Errorf("--job-history-max-bytes must be >= 0, got %d", *historyMaxBytesFlag)
	}
	normalizedNetwork := strings.ToLower(strings.TrimSpace(*networkFlag))
	if normalizedNetwork != "" && normalizedNetwork != "off" && normalizedNetwork != "low" && normalizedNetwork != "full" {
		return fmt.Errorf("invalid --network value %q (expected off, low, or full)", *networkFlag)
	}
	if *cliOnly {
		addr, perr := netip.ParseAddr(*host)
		if perr != nil || !addr.IsLoopback() || addr.Is4In6() {
			return fmt.Errorf("--cli-only requires a numeric loopback --host (127.0.0.0/8 or ::1), got %q", *host)
		}
	}

	apiToken, injectedByLauncher, err := takeAPITokenFromEnv()
	if err != nil {
		return err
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

	sigCtx, stopSignals := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stopSignals()
	serveCtx, cancelServe := context.WithCancel(sigCtx)
	defer cancelServe()
	triggerShutdown := func() {
		cancelServe()
	}
	if *watchParentStdin {
		go func() {
			_, _ = io.Copy(io.Discard, os.Stdin)
			triggerShutdown()
		}()
	}

	explicitCfgPath := strings.TrimSpace(*configFile)
	explicitConfig := explicitCfgPath != ""
	var resolvedPyExec string
	if *pythonBin != "" {
		pyExec := *pythonBin
		if !filepath.IsAbs(pyExec) && strings.ContainsAny(pyExec, `/\`) {
			absPy, aerr := filepath.Abs(pyExec)
			if aerr != nil {
				return fmt.Errorf("resolve --python path: %w", aerr)
			}
			pyExec = absPy
		}
		resolvedPyExec = pyExec
	}
	// Everything this server writes belongs to one of these folders: the job
	// store and library registry's state folder, the workspace, or the app's own.
	refuseNewerData := func(workspaces ...string) error {
		dirs := append(workspaces, *appSupportDir)
		if *jobsDirFlag != "" {
			dirs = append(dirs, jobs.ResolveMigrationStateDir(*jobsDirFlag, "", ""))
		}
		if *libraryRegistryFlag != "" {
			beside := filepath.Join(filepath.Dir(*libraryRegistryFlag), "jobs")
			dirs = append(dirs, jobs.ResolveMigrationStateDir(beside, "", ""))
		}
		return jobs.RefuseNewerData(serveCtx, dirs...)
	}
	loadConfig := func(workspace string) (map[string]any, string, error) {
		doc, path, err := server.LoadEffectiveStartupConfig(server.StartupConfigOptions{
			ExplicitConfigFile: explicitCfgPath,
			WorkspaceDir:       workspace,
			PythonExecutable:   resolvedPyExec,
			AppSupportDir:      *appSupportDir,
			RepoResourcesDir:   *resourcesDir,
		})
		if err != nil {
			return nil, path, fmt.Errorf("load configuration: %w", err)
		}
		return doc, path, nil
	}
	// Preparing the desktop workspace replaces files, so this checks the folders it
	// chooses, and the state folder configured there, first.
	checkDesktopFolders := func(folders ...string) error {
		if err := refuseNewerData(folders...); err != nil {
			return err
		}
		doc, _, err := loadConfig(resolveStartupWorkspaceDir(explicitConfig, folders[0], *appSupportDir))
		if err != nil {
			return err
		}
		return refuseNewerData(stringFromConfigDoc(doc, "state_directory"))
	}

	if !*cliOnly && *bundleRoot != "" {
		if *appSupportDir == "" {
			*appSupportDir = runner.AppSupportDirectory()
		}
		managedRoot, usersRoot, err := runner.PrepareDesktopWorkspaceChecked(serveCtx, *bundleRoot, *appSupportDir, *workspaceDir, checkDesktopFolders)
		if err != nil {
			return fmt.Errorf("prepare desktop workspace: %w", err)
		}
		*bundleRoot = managedRoot
		*workspaceDir = usersRoot
	}
	// Before any service starts: opening the library, for one, can rewrite entries.
	startupWorkspaceDir := resolveStartupWorkspaceDir(explicitConfig, *workspaceDir, *appSupportDir)
	if err := refuseNewerData(*workspaceDir, startupWorkspaceDir); err != nil {
		if sigCtx.Err() != nil {
			return nil
		}
		return err
	}

	pm := runner.NewProcessManager(runner.ProcessManagerOptions{})

	var (
		desktopShutdown    bool
		nativeJobMgr       *jobs.Manager
		nativeLibrarySvc   *library.Service
		mcpJobMgr          *jobs.Manager
		mcpToken           string
		preflightEvaluator jobs.PreflightEvaluator
		nativeAllowed      []string
		browseAllowed      []string
		viewerAllowedRoots []string
		historyPolicy      jobs.HistoryPolicy
	)
	if *historyMinJobsFlag >= 0 || *historyMaxBytesFlag >= 0 {
		historyPolicy = jobs.HistoryPolicy{
			MinJobs:  jobs.DefaultHistoryMinJobs,
			MaxBytes: jobs.DefaultHistoryMaxBytes,
			Explicit: true,
		}
		if *historyMinJobsFlag >= 0 {
			historyPolicy.MinJobs = *historyMinJobsFlag
		}
		if *historyMaxBytesFlag >= 0 {
			historyPolicy.MaxBytes = *historyMaxBytesFlag
		}
	}

	resolvedJobsDir := *jobsDirFlag
	if resolvedJobsDir == "" {
		if *workspaceDir != "" {
			resolvedJobsDir = filepath.Join(*workspaceDir, "server", "jobs")
		} else if *appSupportDir != "" {
			resolvedJobsDir = filepath.Join(*appSupportDir, "server", "jobs")
		}
	}

	effectiveDoc, effectiveCfgPath, cfgErr := loadConfig(startupWorkspaceDir)
	if cfgErr != nil {
		return cfgErr
	}
	// The CLI records its migrations here, and they cover the same genomes and results.
	if err := refuseNewerData(stringFromConfigDoc(effectiveDoc, "state_directory")); err != nil {
		if sigCtx.Err() != nil {
			return nil
		}
		return err
	}

	if *nativeJobs && resolvedJobsDir == "" {
		return errors.New("--native-jobs requires --jobs-dir, --workspace-dir, or --app-support-dir")
	}

	if *nativeJobs || *mcpEnabled || *nativeLibraryFlag || *cliOnly {
		cfgAllowed := server.ExtractAllowedRootsFromDoc(effectiveDoc)
		if err := jobs.ValidateAllowedRoots(allowedFlags); err != nil {
			return fmt.Errorf("invalid --allow root: %w", err)
		}
		if err := jobs.ValidateAllowedRoots(browseAllowedFlags); err != nil {
			return fmt.Errorf("invalid --browse-allow root: %w", err)
		}
		if err := jobs.ValidateAllowedRoots(cfgAllowed); err != nil {
			return fmt.Errorf("invalid server_allowed_paths in config: %w", err)
		}
		if len(allowedFlags) > 0 {
			nativeAllowed = append([]string{}, allowedFlags...)
		} else if *cliOnly {
			// In --cli-only mode the CLI wrapper supplies all validated roots explicitly.
			nativeAllowed = []string{}
		} else {
			// Fail closed with non-nil empty []string{} when no allowed paths are configured.
			nativeAllowed = cfgAllowed
		}
		if *cliOnly {
			browseAllowed = make([]string, len(browseAllowedFlags))
			copy(browseAllowed, browseAllowedFlags)
		} else if len(browseAllowedFlags) > 0 {
			browseAllowed = append([]string{}, browseAllowedFlags...)
		}
	}

	if *viewerFiles && (*cliOnly || *nativeJobs || *nativeLibraryFlag) {
		viewerAllowedRoots = make([]string, 0, len(nativeAllowed))
		for _, raw := range nativeAllowed {
			if raw == "" {
				continue
			}
			abs, aerr := filepath.Abs(raw)
			if aerr != nil {
				return fmt.Errorf("resolve viewer allowed root %q: %w", raw, aerr)
			}
			viewerAllowedRoots = append(viewerAllowedRoots, filepath.Clean(abs))
		}
	}

	if *nativeLibraryFlag {
		regPath := *libraryRegistryFlag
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
		mgDir := *myGenomesDirFlag
		if mgDir == "" {
			mgDir = stringFromConfigDoc(effectiveDoc, "mygenomes_library")
		}
		if mgDir != "" {
			if err := jobs.ValidateAllowedRoots([]string{mgDir}); err != nil {
				return fmt.Errorf("invalid --mygenomes-dir / mygenomes_library: %w", err)
			}
		}
		libraryWorkspaceDir := startupWorkspaceDir
		if libraryWorkspaceDir != "" {
			absolute, err := filepath.Abs(libraryWorkspaceDir)
			if err != nil {
				return fmt.Errorf("resolve library workspace: %w", err)
			}
			libraryWorkspaceDir = absolute
		}
		accessOnly, _ := effectiveDoc["server_allowed_paths_access_only"].(bool)
		nativeLibrarySvc = library.NewService(library.Options{
			WorkspaceDir:           libraryWorkspaceDir,
			AllowedRoots:           nativeAllowed,
			BrowseRoots:            browseAllowed,
			MyGenomesRoot:          mgDir,
			RegistryPath:           regPath,
			CacheDir:               resolveLocalLibraryCacheDir(regPath, *appSupportDir, *cliOnly),
			AllowedRootsAccessOnly: accessOnly,
			AllowDestructive:       *allowDestructive,
		})
		defer func() {
			_ = nativeLibrarySvc.Close()
		}()
	}

	jobAllowed := nativeAllowed
	if !*cliOnly && (*nativeJobs || *mcpEnabled || *nativeLibraryFlag) {
		cfgDir := ""
		if effectiveCfgPath != "" {
			cfgDir = filepath.Dir(effectiveCfgPath)
		}
		jobAllowed = server.MergeAllowedRoots(nativeAllowed, server.ConfiguredDataRootsFromDoc(effectiveDoc, cfgDir, startupWorkspaceDir))
	}

	if *nativeJobs || *mcpEnabled {
		pyExec := resolvedPyExec
		var resolvePy func() (string, []string, error)
		if pyExec == "" {
			supportDir := *appSupportDir
			if supportDir == "" {
				supportDir = runner.AppSupportDirectory()
			}
			resolvePy = func() (string, []string, error) {
				return jobs.ResolveInstalledRuntimePython(supportDir)
			}
		}
		preflightEvaluator = &jobs.PythonPreflightEvaluator{
			Executable:    pyExec,
			ResolvePython: resolvePy,
		}
		spawner := &jobs.ExecWorkerSpawner{
			Executable:    pyExec,
			ResolvePython: resolvePy,
			Args:          []string{"-m", "wgsextract_cli.server.worker"},
		}

		defaultOutdir := resolveConfiguredDefaultOutdirFromDoc(effectiveDoc)

		var cardDefault *bool
		switch strings.ToLower(strings.TrimSpace(*cardFlag)) {
		case "":
		case "true", "1", "yes":
			t := true
			cardDefault = &t
		case "false", "0", "no":
			f := false
			cardDefault = &f
		default:
			return fmt.Errorf("invalid --card value %q (expected true or false)", *cardFlag)
		}

		var workingCopyOverrides map[string]any
		if rawWC := strings.TrimSpace(*workingCopyOverridesFlag); rawWC != "" {
			if err := json.Unmarshal([]byte(rawWC), &workingCopyOverrides); err != nil || workingCopyOverrides == nil {
				return fmt.Errorf("invalid --working-copy-overrides JSON object: %w", err)
			}
		}

		if *nativeJobs {
			if !*cliOnly && *bundleRoot != "" {
				cleanupActivity := prepareDesktopJobActivity()
				defer cleanupActivity()
			}
			// Run one-time on-disk command/op migration before NewManager loads resolvedJobsDir.
			// Skip in --cli-only mode because `wgsextract serve` already runs ensure_migrated()
			// under the CLI state directory's lock before spawning wgsextractd.
			if !*cliOnly {
				// Use nativeAllowed (not jobAllowed) so reference libraries from
				// ConfiguredDataRootsFromConfig are not passed as migration targets.
				migOpts := buildStartupMigrationOptions(
					resolvedJobsDir,
					*workspaceDir,
					*appSupportDir,
					explicitConfig,
					effectiveCfgPath,
					effectiveDoc,
					nativeAllowed,
					*myGenomesDirFlag,
					defaultOutdir,
					*mcpEnabled && !*mcpAllowJobs,
					pyExec,
					resolvePy,
				)
				migOut, migErr := jobs.EnsureStartupMigration(serveCtx, migOpts)
				if serveCtx.Err() != nil {
					return nil
				}
				if errors.Is(migErr, jobs.ErrNewerData) || errors.Is(migErr, jobs.ErrUnreadableMarker) {
					return migErr
				}
				if migErr != nil {
					fmt.Fprintf(os.Stderr, "wgsextractd: command-name migration failed; continuing startup (run 'wgsextract library migrate' to retry): %v\n", migErr)
				} else if migOut.Stderr != "" {
					fmt.Fprintf(os.Stderr, "wgsextractd: command-name migration warning: %s\n", migOut.Stderr)
				}
			}
			mgr, merr := jobs.NewManager(jobs.ManagerOptions{
				JobsDir:              resolvedJobsDir,
				ConfigPath:           explicitCfgPath,
				WorkspaceDir:         startupWorkspaceDir,
				DefaultOutdir:        defaultOutdir,
				Allowed:              jobAllowed,
				MaxJobs:              *maxJobsFlag,
				MaxDownloads:         *maxDownloadsFlag,
				Card:                 cardDefault,
				WorkingCopyOverrides: workingCopyOverrides,
				HistoryPolicy:        historyPolicy,
				Spawner:              spawner,
			})
			if merr != nil {
				return fmt.Errorf("init native job manager: %w", merr)
			}
			nativeJobMgr = mgr
			defer func() {
				if desktopShutdown {
					return
				}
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
			} else {
				mcpCard = cardDefault
			}
			mgr, merr := jobs.NewManager(jobs.ManagerOptions{
				JobsDir:              mcpTempDir,
				ConfigPath:           explicitCfgPath,
				WorkspaceDir:         startupWorkspaceDir,
				DefaultOutdir:        defaultOutdir,
				Allowed:              jobAllowed,
				MaxJobs:              *maxJobsFlag,
				MaxDownloads:         *maxDownloadsFlag,
				Card:                 mcpCard,
				WorkingCopyOverrides: workingCopyOverrides,
				Spawner:              spawner,
			})
			if merr != nil {
				_ = os.RemoveAll(mcpTempDir)
				return fmt.Errorf("init ephemeral MCP job manager: %w", merr)
			}
			mcpJobMgr = mgr
			defer os.RemoveAll(mcpTempDir)
			defer func() {
				if desktopShutdown {
					return
				}
				closeCtx, closeCancel := context.WithTimeout(context.Background(), 5*time.Second)
				_ = mcpJobMgr.Close(closeCtx)
				closeCancel()
			}()
		}
	}

	effectiveRefRemoval := *allowReferenceRemoval
	if !effectiveRefRemoval && !*cliOnly {
		effectiveRefRemoval = serverBoolFromConfigDoc(effectiveDoc, "allow_reference_removal")
	}

	appVersion, appVersionDev := resolveAppVersion()
	serverCfg := server.Config{
		AppVersion:                 appVersion,
		AppVersionDev:              appVersionDev,
		DaemonVersion:              daemonBuildVersion(),
		APIToken:                   apiToken,
		CLIOnly:                    *cliOnly,
		APITokenInjectedByLauncher: injectedByLauncher,
		ConfigFilePath:             explicitCfgPath,
		ExplicitConfigFile:         explicitConfig,
		OnShutdown:                 triggerShutdown,
		ViewerFilesEnabled:         *viewerFiles,
		ViewerAllowedRoots:         viewerAllowedRoots,
		WorkspaceDir:               *workspaceDir,
		ProcessManager:             pm,
		NativeJobManager:           nativeJobMgr,
		NativeLibrary:              nativeLibrarySvc,
		MCPJobManager:              mcpJobMgr,
		PreflightEvaluator:         preflightEvaluator,
		PreflightAllowed:           nativeAllowed,
		AllowDestructive:           *allowDestructive,
		AllowReferenceRemoval:      effectiveRefRemoval,
		MCPEnabled:                 *mcpEnabled,
		MCPAllowJobs:               *mcpAllowJobs,
		MCPToken:                   mcpToken,
		PythonExecutable:           resolvedPyExec,
	}
	if normalizedNetwork != "" {
		mode := normalizedNetwork
		serverCfg.EffectiveNetworkMode = func() string { return mode }
	} else if !*cliOnly {
		serverCfg.DetectNetworkCost = netcost.Detect
	}
	if !*cliOnly {
		serverCfg.NextDistDir = *nextDir
		serverCfg.ClassicWebDir = *classicWebDir
		serverCfg.ClassicDistDir = *classicDistDir
		serverCfg.UIOverride = *uiOverride
		serverCfg.NativePickerPort = pickerPort
		serverCfg.SessionsFilePath = *sessionsFile
		serverCfg.WildcardHost = *host == "0.0.0.0" || *host == "::"
		serverCfg.RemoteBindHosts = remoteBindHosts
		serverCfg.BundleRoot = *bundleRoot
		serverCfg.AppSupportDir = *appSupportDir
		serverCfg.AppSettingsFilePath = *appSettingsFile
		serverCfg.RepoResourcesDir = *resourcesDir
	}

	srv, err := server.New(serverCfg)
	if err != nil {
		return err
	}
	defer srv.Close()

	addr := net.JoinHostPort(*host, strconv.Itoa(*port))
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return fmt.Errorf("listen %s: %w", addr, err)
	}
	defer ln.Close()

	boundPort := ln.Addr().(*net.TCPAddr).Port
	srv.SetListenPort(boundPort)

	if !*cliOnly && effectiveCfgPath != "" {
		if _, err := srv.SyncRemoteListenerFromConfig(); err != nil {
			fmt.Fprintf(os.Stderr, "wgsextractd: remote listener sync warning: %v\n", err)
		}
	}

	if *mcpEnabled && *mcpDiscoveryFile != "" {
		discPath := *mcpDiscoveryFile
		if err := writeMCPDiscoveryAtomic(discPath, fmt.Sprintf("http://127.0.0.1:%d/mcp", boundPort), srv.MCPToken()); err != nil {
			return fmt.Errorf("write --mcp-discovery-file: %w", err)
		}
		defer func() { _ = os.Remove(discPath) }()
	}

	// Do not set WriteTimeout or ReadTimeout: they would cut off long-lived
	// SSE event streams and large byte-range downloads.
	httpSrv := &http.Server{
		Handler:           srv.Handler(),
		ReadHeaderTimeout: server.DefaultHTTPReadHeaderTimeout(),
		IdleTimeout:       server.DefaultHTTPIdleTimeout,
		MaxHeaderBytes:    server.DefaultHTTPMaxHeaderBytes,
	}

	errCh := make(chan error, 1)
	go func() {
		if err := httpSrv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- err
		}
		close(errCh)
	}()

	// Publish desktop/CLI readiness once the HTTP listener is accepting connections,
	// before starting any slow managed Python job server in the background.
	if portFile := os.Getenv("GFC_PORT_FILE"); portFile != "" {
		if err := writePortFileAtomic(portFile, boundPort); err != nil {
			_ = httpSrv.Close()
			return fmt.Errorf("write GFC_PORT_FILE: %w", err)
		}
	} else if !*cliOnly {
		fmt.Printf("WGS Extract GUI Web UI: http://%s/\n", net.JoinHostPort(*host, strconv.Itoa(boundPort)))
	}

	// Prewarm one persistent Python preflight worker in the background once the
	// listener is up so the first user request avoids a cold Python import.
	if *prewarmPython {
		if pyEval := jobs.UnwrapPythonPreflight(preflightEvaluator); pyEval != nil {
			pyEval.StartPrewarm(serveCtx)
		}
	}

	var serveErr error
	select {
	case serveErr = <-errCh:
	case <-serveCtx.Done():
	}
	if injectedByLauncher && !*cliOnly {
		desktopShutdown = true
		return errors.Join(serveErr, srv.ShutdownDesktop(httpSrv, nativeJobMgr, mcpJobMgr))
	}
	if serveErr != nil {
		return serveErr
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	return httpSrv.Shutdown(ctx)
}

func resolveStartupWorkspaceDir(explicitConfig bool, workspaceFlag, appSupportDir string) string {
	wsDir := strings.TrimSpace(workspaceFlag)
	if !explicitConfig && wsDir == "" {
		wsDir = server.DefaultUsersWorkspaceDir(appSupportDir)
	}
	return wsDir
}

func buildStartupMigrationOptions(
	resolvedJobsDir, workspaceDir, appSupportDir string,
	explicitConfig bool,
	effectiveCfgPath string,
	effectiveDoc map[string]any,
	nativeAllowed []string,
	myGenomesDir, defaultOutdir string,
	readOnly bool,
	pyExec string,
	resolvePy func() (string, []string, error),
) jobs.StartupMigrationOptions {
	migrationExtraRoots := make([]string, 0, len(nativeAllowed)+2)
	migrationExtraRoots = append(migrationExtraRoots, nativeAllowed...)
	if myGenomesDir != "" {
		migrationExtraRoots = append(migrationExtraRoots, myGenomesDir)
	}
	if defaultOutdir != "" {
		migrationExtraRoots = append(migrationExtraRoots, defaultOutdir)
	}
	var migrationExcludeDirs []string
	if !explicitConfig {
		// In default merged config discovery, forward the merged effective roots and
		// exclusions so settings inherited from lower config layers (e.g. legacy
		// reference_library/temp_directory or external mygenomes_library/outdir)
		// are honored by startup migration. Explicit --config-file remains strictly
		// isolated to that single file via ConfigPath.
		docRoots, docExcludes := jobs.ExtractMigrationPathsFromDoc(effectiveDoc)
		migrationExtraRoots = append(migrationExtraRoots, docRoots...)
		migrationExcludeDirs = append(migrationExcludeDirs, docExcludes...)
	}
	return jobs.StartupMigrationOptions{
		JobsDir:       resolvedJobsDir,
		WorkspaceDir:  workspaceDir,
		AppSupportDir: appSupportDir,
		ConfigPath:    effectiveCfgPath,
		ExtraRoots:    migrationExtraRoots,
		ExcludeDirs:   migrationExcludeDirs,
		ReadOnly:      readOnly,
		Executable:    pyExec,
		ResolvePython: resolvePy,
	}
}

func stringFromConfigDoc(doc map[string]any, key string) string {
	if len(doc) == 0 || key == "" {
		return ""
	}
	if v, ok := doc[key].(string); ok {
		return v
	}
	return ""
}

func serverBoolFromConfigDoc(doc map[string]any, key string) bool {
	if len(doc) == 0 || key == "" {
		return false
	}
	if srvTbl, ok := doc["server"].(map[string]any); ok {
		if v, ok := srvTbl[key].(bool); ok {
			return v
		}
	}
	return false
}

func readServerBoolFromConfig(configPath, key string) bool {
	if configPath == "" || key == "" {
		return false
	}
	raw, err := os.ReadFile(configPath)
	if err != nil {
		return false
	}
	var doc map[string]any
	if err := toml.Unmarshal(raw, &doc); err != nil || doc == nil {
		return false
	}
	return serverBoolFromConfigDoc(doc, key)
}

func resolveConfiguredDefaultOutdirFromDoc(doc map[string]any) string {
	raw := stringFromConfigDoc(doc, "output_directory")
	if raw == "" || jobs.ValidateAllowedRoots([]string{raw}) != nil {
		return ""
	}
	if strings.HasPrefix(raw, "~") {
		if home, err := os.UserHomeDir(); err == nil && home != "" {
			if raw == "~" {
				raw = home
			} else if raw[1] == '/' || raw[1] == '\\' {
				raw = filepath.Join(home, raw[2:])
			}
		}
	}
	if !filepath.IsAbs(raw) || jobs.ValidateAllowedRoots([]string{raw}) != nil {
		return ""
	}
	cleaned := filepath.Clean(raw)
	if resolved, err := filepath.EvalSymlinks(cleaned); err == nil && resolved != "" {
		return resolved
	}
	return cleaned
}

func writePortFileAtomic(dest string, port int) error {
	dir := filepath.Dir(dest)
	tmp, err := os.CreateTemp(dir, ".wgsextractd-port-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	defer os.Remove(tmpName)
	if _, err := fmt.Fprintf(tmp, "%d\n", port); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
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
	defer os.Remove(tmpName)
	_ = tmp.Chmod(0o600)
	if _, err := tmp.Write(payload); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(tmpName, dest)
}

// resolveLocalLibraryCacheDir keeps desktop caches inside app-owned local data so
// uninstall can remove them without touching shared CLI state. CLI-only servers
// retain their OS cache location. Neither derives storage from the registry's
// parent directory, which may sit on NAS.
func resolveLocalLibraryCacheDir(registryPath, appSupportDir string, cliOnly bool) string {
	base := strings.TrimSpace(appSupportDir)
	if cliOnly {
		cacheDir, err := os.UserCacheDir()
		if err != nil || strings.TrimSpace(cacheDir) == "" {
			return ""
		}
		base = filepath.Join(strings.TrimSpace(cacheDir), "wgsextract")
	} else if base == "" {
		base = runner.AppSupportDirectory()
	}
	key := strings.TrimSpace(registryPath)
	if abs, aerr := filepath.Abs(key); aerr == nil {
		key = filepath.Clean(abs)
	}
	sum := sha256.Sum256([]byte(key))
	return filepath.Join(base, "library-cache", hex.EncodeToString(sum[:8]))
}

// releaseVersion is set by release packagers with -ldflags -X.
var releaseVersion string

// resolveAppVersion returns the desktop application version and whether this is
// a development build from a source checkout (without a packaged releaseVersion).
func resolveAppVersion() (string, bool) {
	if v := strings.TrimSpace(strings.TrimPrefix(releaseVersion, "v")); v != "" {
		return v, false
	}
	if v := strings.TrimSpace(strings.TrimPrefix(os.Getenv("WGSEXTRACT_APP_VERSION"), "v")); v != "" {
		return v, false
	}
	return "", true
}

var pseudoVersionPattern = regexp.MustCompile(`^v[0-9]+\.[0-9]+\.[0-9]+-(?:[0-9A-Za-z.-]+\.)?[0-9]{14}-[0-9a-f]+(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$`)

// daemonBuildVersion reports local build metadata, without launching the CLI.
func daemonBuildVersion() string {
	if releaseVersion != "" {
		return releaseVersion
	}
	info, ok := debug.ReadBuildInfo()
	if !ok {
		return ""
	}
	return daemonVersionFromBuildInfo(info)
}

func daemonVersionFromBuildInfo(info *debug.BuildInfo) string {
	if info.Main.Version != "" && info.Main.Version != "(devel)" &&
		!strings.HasPrefix(info.Main.Version, "v0.0.0-") && !pseudoVersionPattern.MatchString(info.Main.Version) {
		return info.Main.Version
	}
	revision := ""
	modified := false
	for _, setting := range info.Settings {
		if setting.Key == "vcs.revision" {
			revision = setting.Value
		}
		if setting.Key == "vcs.modified" {
			modified = setting.Value == "true"
		}
	}
	if len(revision) > 12 {
		revision = revision[:12]
	}
	if revision != "" && modified {
		revision += "-dirty"
	}
	return revision
}
