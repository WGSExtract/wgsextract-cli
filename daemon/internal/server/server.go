package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobserver"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/mcp"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/viewer"
)

var (
	defaultServerPolicy                  = policy.Default()
	defaultMaxJSONBodyBytes              = defaultServerPolicy.Limits.HTTP.MaxBodyBytes
	defaultLoginBodyReadTimeout          = time.Duration(defaultServerPolicy.Limits.HTTP.LoginBodyReadTimeoutSeconds) * time.Second
	defaultUpstreamResponseHeaderTimeout = time.Duration(defaultServerPolicy.Limits.HTTP.UpstreamResponseHeaderTimeoutSeconds) * time.Second
)

// Config configures the Phase 1 wgsextractd HTTP bridge server.
type Config struct {
	// APIToken is the per-launch loopback token shared with Tauri (GFC_API_TOKEN), or the
	// CLI Bearer token when CLIOnly is true.
	APIToken string
	// CLIOnly restricts the listener to the selected CLI protocol (/v1 and/or /mcp),
	// authenticates /v1 with Authorization: Bearer, refuses all desktop /api/* and UI
	// routes with 404, and disables desktop remote-listener synchronization.
	CLIOnly bool
	// APITokenInjectedByLauncher omits the token meta value from served HTML when Tauri injects it directly.
	APITokenInjectedByLauncher bool
	// NextDistDir is the directory containing the built /next/ SPA assets (served via os.OpenRoot).
	NextDistDir string
	// ClassicWebDir is the directory containing Classic UI index.html and styles.css (served via os.OpenRoot).
	ClassicWebDir string
	// ClassicDistDir is the directory containing Classic UI built client assets such as web/src/client/app.js.
	ClassicDistDir string
	// UIOverride selects "next" or "classic" for "/" when both UIs are configured.
	UIOverride string
	// UpstreamURL is the optional numeric-loopback Python job-server base URL for /v1/* and /api/next/* proxying.
	UpstreamURL *url.URL
	// UpstreamToken is the daemon-held bearer token authenticating requests to UpstreamURL.
	// Required whenever UpstreamURL is non-nil.
	UpstreamToken string
	// NativePickerPort is Tauri's loopback native file dialog HTTP port (GFC_NATIVE_PICKER_PORT).
	NativePickerPort int
	// ConfigFilePath is the optional path to config.toml storing [remote_access] and [server] settings.
	ConfigFilePath string
	// ExplicitConfigFile is true when the caller explicitly passed --config / --config-file,
	// isolating config reads, workers, and preflight to ConfigFilePath alone (no legacy or machine layering).
	ExplicitConfigFile bool
	// MachineConfigFilePath is the optional path to a machine-wide install's default config.toml.
	MachineConfigFilePath string
	// SessionsFilePath is the optional path to remote-sessions.json for persistent sessions.
	SessionsFilePath string
	// RemotePasswordHash is an optional in-memory scrypt hash used in tests when ConfigFilePath is empty.
	RemotePasswordHash string
	// RemotePort is an optional in-memory configured remote port when ConfigFilePath is empty.
	RemotePort int
	// ListenPort is the desktop loopback listener port (updated via SetListenPort when binding :0).
	ListenPort int
	// ExtraHostnames adds explicitly allowed Host headers to the server.
	ExtraHostnames []string
	// WildcardHost is true when the primary desktop server was explicitly bound to a wildcard address.
	WildcardHost bool
	// RemoteBindHosts overrides bind addresses for the optional remote listener (defaults to ["::", "0.0.0.0"]).
	RemoteBindHosts []string
	// DiscoverAddresses overrides machine remote address discovery (useful in tests).
	DiscoverAddresses func(extraAllowedHosts []string) (DiscoveredRemoteAddresses, error)
	// PasswordCrypto overrides scrypt hashing/verification (inject fast crypto in non-crypto tests under -race).
	PasswordCrypto *auth.PasswordCrypto
	// SessionStoreOptions optionally customizes session store clock, lifetime, and rate-limit settings.
	SessionStoreOptions *auth.SessionStoreOptions
	// MaxBodyBytes bounds JSON API request bodies (defaults to 1 MiB).
	MaxBodyBytes int64
	// LoginBodyReadTimeout bounds reading the POST /api/remote-access/login body so incomplete
	// requests cannot hold login rate-limiter reservations indefinitely (defaults to 5s).
	LoginBodyReadTimeout time.Duration
	// UpstreamResponseHeaderTimeout bounds waiting for upstream HTTP response headers without
	// limiting SSE body streaming after headers arrive (defaults to 15s).
	UpstreamResponseHeaderTimeout time.Duration
	// OnShutdown is invoked asynchronously when POST /api/shutdown is authorized.
	OnShutdown func()
	// ViewerFilesEnabled enables GET/HEAD /v1/viewer-file confined byte-range serving.
	ViewerFilesEnabled bool
	// ViewerAllowedRoots pins the allowed root directories for /v1/viewer-file (falls back to upstream /v1 allowed_paths when empty).
	ViewerAllowedRoots []string
	// WorkspaceDir is the user's WGS Extract workspace directory (containing config.toml).
	WorkspaceDir string
	// BundleRoot is the active bundle directory for /api/open-bundle-workspace and relative result paths.
	BundleRoot string
	// AppSupportDir is the app support directory included in /api/storage/summary.
	AppSupportDir string
	// AppSettingsFilePath is the optional JSON file storing UI preference and network settings.
	AppSettingsFilePath string
	// Component versions are optional local metadata reported by /api/next/settings.
	AppVersion    string
	AppVersionDev bool
	CLIVersion    string
	DaemonVersion string
	// OpenerLauncher overrides OS process launching for detached open/reveal routes (useful in tests).
	OpenerLauncher opener.LaunchFunc
	// EffectiveNetworkMode optionally overrides the effective network mode ("off", "low", "full") for guarded reruns.
	EffectiveNetworkMode func() string
	// DetectNetworkCost optionally probes OS connection cost ("unconstrained", "constrained", "unknown").
	// When nil and EffectiveNetworkMode is nil, unknown cost is assumed (mapping automatic -> low).
	DetectNetworkCost func() string
	// StreamWriteTimeout bounds individual HTTP stream writes so slow/stalled readers cannot block cancellation.
	StreamWriteTimeout time.Duration
	// ManageJobServer enables daemon supervision and bundle-switch/post-setup lifecycle for manifest.jobServer.
	ManageJobServer bool
	// ToolsInventoryProvider optionally supplies tool inventory data for POST /api/next/tools.
	ToolsInventoryProvider func(ctx context.Context, diagnostics bool) (map[string]any, error)
	// StorageClassifier optionally classifies storage paths ("", "cloud", "network") for POST /api/next/settings/storage.
	StorageClassifier func(ctx context.Context, paths []string) ([]string, error)
	// JobServerLifecycle optionally controls restarting the running local job server when
	// Settings adds/removes allowed folders or applies pending restarts.
	JobServerLifecycle *JobServerLifecycle
	// JobServerManager optionally supplies a managed Python job server supervised by the daemon.
	// When set and JobServerLifecycle is nil, it is wired automatically into JobServerLifecycle.
	JobServerManager *jobserver.Manager
	// ProcessManager optionally supplies the tracked child-process manager for Classic actions/setup.
	ProcessManager *runner.ProcessManager
	// RepoResourcesDir optionally points to the directory containing BuiltinStrings/strings.<code>.toml.
	RepoResourcesDir string
	// DefaultLocale optionally sets the default locale code for /api/manifest.
	DefaultLocale string
	// WorkspaceMoveFunc optionally performs workspace relocation for POST /api/workspace-location/move.
	WorkspaceMoveFunc func(ctx context.Context, target WorkspaceMoveTarget, emit func(map[string]any)) (string, error)
	// BundleLoaderFunc optionally overrides loading a bundle path for POST /api/bundle/load.
	BundleLoaderFunc func(ctx context.Context, bundlePath string) (string, *runner.BundleManifest, error)
	// IsOnlineOnlyPath optionally overrides platform cloud-offline metadata inspection (useful in tests).
	IsOnlineOnlyPath func(ctx context.Context, filePath string) (bool, error)
	// NativeJobManager optionally supplies the Phase 2 native Go job manager + SSE EventHub.
	// When non-nil, job listing/detail/cancel/log/history/SSE routes are served natively in Go.
	NativeJobManager *jobs.Manager
	// NativeLibrary optionally supplies the Phase 3 native Go library scanner + My Genomes registry.
	// When non-nil, GET /v1/library and GET /api/next/library are served natively in Go
	// (leaving Phase 1 upstream proxy mode intact when nil).
	NativeLibrary *library.Service
	// MCPJobManager optionally supplies an isolated ephemeral JobManager dedicated to /mcp.
	// When nil and MCPEnabled is true, Server provisions and cleans up its own ephemeral temp-dir manager
	// so MCP never exposes or mutates persistent desktop job history.
	MCPJobManager *jobs.Manager
	// PreflightEvaluator optionally supplies Phase 2 operation catalog, estimation, and preflight delegation.
	// When set alongside NativeJobManager, /v1/ops, /v1/operations, /v1/ops/{op}, and /v1/estimate are served natively.
	PreflightEvaluator jobs.PreflightEvaluator
	// MaxConcurrentPreflight optionally bounds simultaneous preflight/catalog/estimate/lookup calls
	// shared across native HTTP and MCP (defaults to jobs.DefaultMaxConcurrentPreflight).
	MaxConcurrentPreflight int
	// PreflightAllowed optionally overrides allowed roots passed to PreflightEvaluator and Go admission checks.
	// Preserves nil (inherit from NativeJobManager) vs non-nil empty []string{} (deny all).
	PreflightAllowed []string
	// AllowDestructive permits destructive operations in native ops and MCP modes.
	AllowDestructive bool
	// AllowReferenceRemoval permits authenticated catalog reference removal (ref/remove
	// with confirmation token) on loopback HTTP even when AllowDestructive is false.
	AllowReferenceRemoval bool
	// MCPEnabled enables the native Go Streamable HTTP JSON-RPC 2.0 endpoint at /mcp.
	MCPEnabled bool
	// MCPAllowJobs enables mutating job tools and cancel_job on /mcp (read-only queries only when false).
	MCPAllowJobs bool
	// MCPToken optionally sets the dedicated bearer token for /mcp. Must be distinct from APIToken;
	// when empty and MCPEnabled is true, a fresh per-launch credential is generated automatically.
	MCPToken string
	// MCPInputTimeout optionally bounds MCP POST request body reads (defaults to mcp.DefaultInputTimeout).
	MCPInputTimeout time.Duration
	// SSEKeepalive optionally overrides the SSE heartbeat keepalive interval (defaults to 15s).
	SSEKeepalive time.Duration
	// SSEWriteTimeout optionally overrides individual SSE frame write deadlines (defaults to 5s).
	SSEWriteTimeout time.Duration
	// CommandCertifications optionally overrides the command -> certification level map
	// used by POST /api/certification/open (defaults to reading shared/generated/command-certifications.js from ClassicDistDir).
	CommandCertifications map[string]string
	// RemoteViewerConfigFile optionally overrides the private RemoteViewer/config.toml path.
	RemoteViewerConfigFile string
	// PythonExecutable is the optional explicit --python interpreter path whose environment bin
	// directories are prepended to PATH for viewer/subprocess helpers when started outside an
	// activated Pixi/conda/venv shell.
	PythonExecutable string
	// ViewerReferenceResolver optionally overrides executing scripts/viewer-reference.{sh,ps1} (useful in tests).
	ViewerReferenceResolver viewer.ReferenceResolverFunc
	// ViewerReadHook optionally observes completed local /viewer-data/* byte reads (useful in tests).
	ViewerReadHook func(viewer.ByteRead)
}

// NewJobServerLifecycle adapts a managed jobserver.Manager directly into Slice 2's
// JobServerLifecycle restart contract (used by applyAllowedRoots).
func NewJobServerLifecycle(mgr *jobserver.Manager) *JobServerLifecycle {
	if mgr == nil {
		return nil
	}
	lc := &JobServerLifecycle{
		Stop: func(ctx context.Context) error {
			return mgr.Stop(ctx, nil)
		},
		Start: func(ctx context.Context) (*url.URL, string, bool, error) {
			return mgr.StartForServer(ctx)
		},
	}
	if addr := mgr.ActiveAddress(); addr != nil {
		v := addr.DestructiveAllowed
		lc.ActiveDestructiveAllowed = &v
	}
	return lc
}

// JobServerLifecycle controls stopping and restarting the local upstream job server
// when Settings changes allowed folders or destructive-removal permissions.
type JobServerLifecycle struct {
	// Stop stops the active job server instance.
	Stop func(ctx context.Context) error
	// Start launches a replacement job server using the updated config.toml and returns
	// its loopback URL, bearer token, and whether destructive removals are active.
	Start func(ctx context.Context) (upstream *url.URL, token string, destructiveAllowed bool, err error)
	// ActiveDestructiveAllowed optionally reports whether the initial job server allows removals.
	ActiveDestructiveAllowed *bool
}

type workspaceSnapshot struct {
	upstream      *url.URL
	upstreamToken string
	managed       bool
	nativeJobs    *jobs.Manager
	nativeLibrary *library.Service
	generation    uint64
	ctx           context.Context
	admissionGate chan struct{}
}

type admittedBundleRun struct {
	gen    int64
	cancel context.CancelFunc
	done   chan struct{}
}

type requestAuthInfo struct {
	desktopAuthenticated bool
	remoteSession        *auth.SessionSummary
	config               auth.RemoteAccessConfig
	listenPort           int
	isRemoteListener     bool
}

// ValidateLocalJobServerURL verifies that u targets a numeric loopback job server
// (127.0.0.0/8 or ::1, http or https, no credentials, query, fragment, or extra path).
func ValidateLocalJobServerURL(u *url.URL) (*url.URL, error) {
	if u == nil {
		return nil, errors.New("upstream URL is nil")
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme != "http" && scheme != "https" {
		return nil, fmt.Errorf("upstream URL scheme %q must be http or https", u.Scheme)
	}
	if u.User != nil {
		return nil, errors.New("upstream URL must not contain userinfo")
	}
	if u.RawQuery != "" || u.ForceQuery {
		return nil, errors.New("upstream URL must not contain a query string")
	}
	if u.Fragment != "" {
		return nil, errors.New("upstream URL must not contain a fragment")
	}
	host := u.Hostname()
	addr, err := netip.ParseAddr(host)
	if err != nil {
		return nil, fmt.Errorf("upstream URL host %q must be a numeric loopback IP", host)
	}
	isIPv4Loopback := addr.Is4() && addr.As4()[0] == 127
	isIPv6Loopback := addr.Is6() && !addr.Is4In6() && addr.IsLoopback()
	if !isIPv4Loopback && !isIPv6Loopback {
		return nil, fmt.Errorf("upstream URL host %q must be numeric loopback (127.0.0.0/8 or ::1)", host)
	}
	trimmedPath := strings.TrimRight(u.Path, "/")
	if trimmedPath != "" {
		return nil, fmt.Errorf("upstream URL must not include path %q", u.Path)
	}
	cp := *u
	cp.Scheme = scheme
	cp.Path = ""
	cp.RawPath = ""
	return &cp, nil
}

// Server implements the Phase 1 Go HTTP bridge, dual-listener remote access,
// confined static asset serving, and upstream reverse-proxy forwarding.
type Server struct {
	cfg            Config
	nextRoot       *confined.Reader
	classicWebRoot *confined.Reader
	classicDist    *confined.Reader
	sessions       *auth.SessionStore
	crypto         auth.PasswordCrypto
	transport      *http.Transport
	upstreamClient *http.Client
	pickerClient   *http.Client
	remoteListener *RemoteListener

	serverCtx    context.Context
	serverCancel context.CancelFunc
	closeOnce    sync.Once
	closeErr     error

	listenPort atomic.Int64

	remoteTransitionMu  sync.Mutex
	inMemoryRemoteMu    sync.RWMutex
	inMemoryRemote      auth.RemoteAccessConfig
	appSettingsMu       sync.RWMutex
	inMemoryAppSettings map[string]any

	resultPaths          *opener.ResultPaths
	rerunApprovals       *rerunApprovalStore
	downloadApprovals    *downloadApprovalStore
	refDownloadApprovals *downloadApprovalStore
	problemReportDrafts  *problemReportDraftStore
	liveJobCards         *liveJobCardStore
	certificationsOnce   sync.Once
	certificationsMap    map[string]string
	pinnedViewerRoots    []pinnedRoot
	viewerRootsPinned    bool
	viewerFiles          *viewer.FileStore
	remoteViewer         *viewer.RemoteViewer

	pm            *runner.ProcessManager
	jobMgrMu      sync.RWMutex
	jobMgr        *jobserver.Manager
	setupLocker   *runner.SetupLocker
	setupEventLog setupEventLog

	bundleTransitionMu      sync.Mutex
	bundleMu                sync.RWMutex
	bundleRoot              string
	workspaceDir            string
	configFilePath          string
	manifest                *runner.BundleManifest
	bundleGeneration        int64
	setupRevision           int64
	setupContextChanging    bool
	workspaceMoveRevision   string
	dynamicActions          map[string][]runner.ActionSpec
	nextAdmittedRunID       uint64
	admittedRuns            map[uint64]*admittedBundleRun
	bundleStateWarnings     map[string]string
	admittedStateWrites     int
	admittedStateWritesIdle chan struct{}

	// Optional white-box test hooks (nil in production).
	onBeforeWorkspaceLocationRetry func()
	onBeforeStateWriteAdmit        func()
	onAfterStateWriteWait          func()
	onBeforeStateWriteWait         func()
	onBeforeNativeSubmit           func()
	onResultReaderWait             func(gen uint64)
	onRestartAdmissionWait         func()
	// onSettingsDiskRead observes parsed-cache misses, not content validation reads.
	onSettingsReadComplete func(kind, path string)
	onSettingsDiskRead     func(kind, path string)
	renameForMove          func(from, to string) error

	settingsCache settingsFileCache

	pickedBundlesMu sync.Mutex
	pickedBundles   map[string]struct{}
	pickedOrder     []string

	activeRunsMu    sync.Mutex
	activeRuns      map[string]*activeActionRun
	workspaceMoveMu sync.Mutex

	jobRestartMu               sync.Mutex
	destructivePublishMu       sync.Mutex
	restartStateMu             sync.RWMutex
	rootsRestartRequired       bool
	rootsUpstreamRestartFailed bool
	dynamicBaseAllowed         []string
	hasDynamicBaseAllowed      bool
	baseNativeAllowed          []string
	hasBaseNativeAllowed       bool
	baseMCPAllowed             []string
	hasBaseMCPAllowed          bool
	rootsRestartFailed         bool
	activeDestructiveAllowed   *bool

	resultReadersMu   sync.Mutex
	resultReadersCond *sync.Cond
	resultReaders     map[uint64]int

	preflight                 jobs.PreflightEvaluator
	cliRuntimeProbeMu         sync.Mutex
	cliRuntimeProbeGeneration uint64
	cliRuntimeProbePath       string
	cliRuntimeProbeOK         bool
	cliRuntimeProbeDone       bool
	cliRuntimeProbeAt         time.Time
	libraryScans              *libraryScanStore
	refProbeCache             *referenceProbeCache
	toolsProbeCache           *toolsProbeCache
	classicToolsList          *classicToolsListCache
	comparisonSlot            *comparisonSlot
	mcpHandler                *mcp.Handler
	mcpToken                  string
	mcpManager                *jobs.Manager
	mcpOwnedManager           *jobs.Manager
	mcpTempDir                string

	workspaceMu       sync.RWMutex
	workspaceClosed   bool
	workspace         *workspaceGeneration
	ownedNativeJobs   map[*jobs.Manager]struct{}
	nativeJobsClosing bool
}

// New constructs a Server, validates upstream configuration, opens confined os.Root handles
// for configured UI directories, initializes the persistent session store, and prepares the
// optional remote listener.
func New(cfg Config) (*Server, error) {
	if cfg.MaxBodyBytes <= 0 {
		cfg.MaxBodyBytes = defaultMaxJSONBodyBytes
	}
	if cfg.LoginBodyReadTimeout <= 0 {
		cfg.LoginBodyReadTimeout = defaultLoginBodyReadTimeout
	}
	if cfg.UpstreamResponseHeaderTimeout <= 0 {
		cfg.UpstreamResponseHeaderTimeout = defaultUpstreamResponseHeaderTimeout
	}

	if cfg.PreflightAllowed != nil {
		if err := jobs.ValidateAllowedRoots(cfg.PreflightAllowed); err != nil {
			return nil, fmt.Errorf("invalid PreflightAllowed: %w", err)
		}
	}

	var validatedUpstream *url.URL
	upstreamToken := strings.TrimSpace(cfg.UpstreamToken)
	upstreamManaged := false
	if cfg.UpstreamURL != nil {
		u, err := ValidateLocalJobServerURL(cfg.UpstreamURL)
		if err != nil {
			return nil, fmt.Errorf("invalid upstream URL: %w", err)
		}
		if upstreamToken == "" {
			return nil, errors.New("upstream bearer token is required when upstream URL is configured")
		}
		validatedUpstream = u
		if cfg.JobServerManager != nil {
			if addr := cfg.JobServerManager.ActiveAddress(); addr != nil && addr.BaseURL != nil &&
				addr.BaseURL.String() == u.String() && addr.Token == upstreamToken {
				upstreamManaged = true
			}
		}
	} else if cfg.JobServerManager != nil {
		if addr := cfg.JobServerManager.ActiveAddress(); addr != nil && addr.BaseURL != nil && addr.Token != "" {
			u, err := ValidateLocalJobServerURL(addr.BaseURL)
			if err == nil {
				validatedUpstream = u
				upstreamToken = addr.Token
				upstreamManaged = true
			}
		}
	}
	pm := cfg.ProcessManager
	if pm == nil {
		pm = runner.NewProcessManager(runner.ProcessManagerOptions{})
	}

	var nextRoot, classicWebRoot, classicDist *confined.Reader
	cleanupRoots := func() {
		_ = nextRoot.Close()
		_ = classicWebRoot.Close()
		_ = classicDist.Close()
	}

	if cfg.NextDistDir != "" {
		r, err := confined.OpenRoot(cfg.NextDistDir)
		if err != nil {
			cleanupRoots()
			return nil, fmt.Errorf("open next dist root: %w", err)
		}
		nextRoot = r
	}
	if cfg.ClassicWebDir != "" {
		r, err := confined.OpenRoot(cfg.ClassicWebDir)
		if err != nil {
			cleanupRoots()
			return nil, fmt.Errorf("open classic web root: %w", err)
		}
		classicWebRoot = r
	}
	if cfg.ClassicDistDir != "" {
		r, err := confined.OpenRoot(cfg.ClassicDistDir)
		if err != nil {
			cleanupRoots()
			return nil, fmt.Errorf("open classic dist root: %w", err)
		}
		classicDist = r
	}

	storeOpts := auth.SessionStoreOptions{}
	if cfg.SessionStoreOptions != nil {
		storeOpts = *cfg.SessionStoreOptions
	}
	if storeOpts.StorePath == nil && cfg.SessionsFilePath != "" {
		pathCopy := cfg.SessionsFilePath
		storeOpts.StorePath = func() string { return pathCopy }
	}
	sessions := auth.NewSessionStore(storeOpts)

	crypto := auth.DefaultPasswordCrypto()
	if cfg.PasswordCrypto != nil {
		crypto = *cfg.PasswordCrypto
	}

	transport := &http.Transport{
		Proxy: nil, // loopback/local daemon traffic must never inherit HTTP_PROXY
		DialContext: (&net.Dialer{
			Timeout:   5 * time.Second,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		ForceAttemptHTTP2:     false,
		MaxIdleConns:          64,
		MaxIdleConnsPerHost:   16,
		IdleConnTimeout:       90 * time.Second,
		ResponseHeaderTimeout: cfg.UpstreamResponseHeaderTimeout, // bounds headers only; SSE bodies stream indefinitely
	}

	// Separate transport for native picker because the OS file dialog blocks until the user responds.
	pickerTransport := transport.Clone()
	pickerTransport.ResponseHeaderTimeout = 5 * time.Minute

	remoteViewerConfigPath := strings.TrimSpace(cfg.RemoteViewerConfigFile)
	if remoteViewerConfigPath == "" {
		appSup := cfg.AppSupportDir
		if appSup == "" {
			appSup = runner.AppSupportDirectory()
		}
		remoteViewerConfigPath = filepath.Join(appSup, "RemoteViewer", "config.toml")
	}

	serverCtx, serverCancel := context.WithCancel(context.Background())
	s := &Server{
		cfg:            cfg,
		nextRoot:       nextRoot,
		classicWebRoot: classicWebRoot,
		classicDist:    classicDist,
		sessions:       sessions,
		crypto:         crypto,
		transport:      transport,
		upstreamClient: &http.Client{
			Transport: transport,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
		pickerClient: &http.Client{
			Transport: pickerTransport,
			Timeout:   5 * time.Minute,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
		serverCtx:    serverCtx,
		serverCancel: serverCancel,
		inMemoryRemote: auth.RemoteAccessConfig{
			Enabled:      cfg.RemotePasswordHash != "",
			PasswordHash: cfg.RemotePasswordHash,
			RemotePort:   cfg.RemotePort,
		},
		inMemoryAppSettings:  make(map[string]any),
		resultPaths:          opener.NewResultPaths(),
		rerunApprovals:       newRerunApprovalStore(nil),
		downloadApprovals:    newDownloadApprovalStore(nil),
		refDownloadApprovals: newDownloadApprovalStore(nil),
		problemReportDrafts:  newProblemReportDraftStore(nil),
		liveJobCards:         newLiveJobCardStore(),
		pinnedViewerRoots:    pinAllowedRoots(cfg.ViewerAllowedRoots),
		viewerRootsPinned:    cfg.ViewerAllowedRoots != nil || cfg.CLIOnly,
		viewerFiles:          viewer.NewFileStore(cfg.ViewerReadHook),
		remoteViewer:         viewer.NewRemoteViewer(viewer.NewRemoteConnection(remoteViewerConfigPath)),
		pm:                   pm,
		jobMgr:               cfg.JobServerManager,
		setupLocker:          runner.NewSetupLocker(),
		bundleRoot:           cfg.BundleRoot,
		workspaceDir:         cfg.WorkspaceDir,
		configFilePath:       cfg.ConfigFilePath,
		dynamicActions:       make(map[string][]runner.ActionSpec),
		admittedRuns:         make(map[uint64]*admittedBundleRun),
		bundleStateWarnings:  make(map[string]string),
		pickedBundles:        make(map[string]struct{}),
		activeRuns:           make(map[string]*activeActionRun),
		resultReaders:        make(map[uint64]int),
		libraryScans:         newLibraryScanStore(),
		refProbeCache:        newReferenceProbeCache(),
		toolsProbeCache:      newToolsProbeCache(),
		classicToolsList:     newClassicToolsListCache(serverCtx),
		comparisonSlot:       newComparisonSlot(),
	}
	s.publishWorkspaceLocked(workspaceSnapshot{
		upstream:      validatedUpstream,
		upstreamToken: upstreamToken,
		managed:       upstreamManaged,
		nativeJobs:    cfg.NativeJobManager,
		nativeLibrary: cfg.NativeLibrary,
	}, false)
	s.resultReadersCond = sync.NewCond(&s.resultReadersMu)
	s.bindConfigFingerprint(cfg.NativeJobManager)
	if cfg.PreflightAllowed != nil {
		s.baseNativeAllowed = cloneAllowedRoots(cfg.PreflightAllowed)
		s.hasBaseNativeAllowed = true
	} else if cfg.NativeJobManager != nil {
		s.baseNativeAllowed = cloneAllowedRoots(cfg.NativeJobManager.Allowed())
		s.hasBaseNativeAllowed = true
	}
	if cfg.JobServerManager != nil {
		cfg.JobServerManager.SetOnExit(s.onManagedJobServerExit)
	}
	if s.cfg.JobServerLifecycle == nil && (cfg.JobServerManager != nil || cfg.ManageJobServer) {
		lc := &JobServerLifecycle{
			Stop: func(ctx context.Context) error {
				if jm := s.currentJobManager(); jm != nil {
					return jm.Stop(ctx, nil)
				}
				return nil
			},
			Start: func(ctx context.Context) (*url.URL, string, bool, error) {
				jm := s.currentJobManager()
				if jm == nil {
					return nil, "", false, jobserver.ErrJobServerUnavailable
				}
				return jm.StartForServer(ctx)
			},
		}
		if cfg.JobServerManager != nil {
			if addr := cfg.JobServerManager.ActiveAddress(); addr != nil {
				v := addr.DestructiveAllowed
				lc.ActiveDestructiveAllowed = &v
			}
		}
		s.cfg.JobServerLifecycle = lc
	}
	if s.cfg.JobServerLifecycle != nil && s.cfg.JobServerLifecycle.ActiveDestructiveAllowed != nil {
		v := *s.cfg.JobServerLifecycle.ActiveDestructiveAllowed
		s.activeDestructiveAllowed = &v
	}
	if cfg.NativeLibrary != nil {
		effectiveDestructive := cfg.AllowDestructive
		if s.activeDestructiveAllowed != nil {
			effectiveDestructive = *s.activeDestructiveAllowed
		}
		cfg.NativeLibrary.SetAllowDestructive(effectiveDestructive)
	}
	s.listenPort.Store(int64(cfg.ListenPort))
	if cfg.PreflightEvaluator != nil {
		s.preflight = jobs.LimitPreflightEvaluator(cfg.PreflightEvaluator, cfg.MaxConcurrentPreflight)
	}
	if cfg.MCPEnabled {
		mcpToken := strings.TrimSpace(cfg.MCPToken)
		if mcpToken == "" {
			var genErr error
			mcpToken, genErr = auth.GenerateAPIToken()
			if genErr != nil {
				_ = s.Close()
				return nil, fmt.Errorf("generate MCP token: %w", genErr)
			}
		} else if auth.ValidAPIToken(mcpToken, cfg.APIToken) {
			_ = s.Close()
			return nil, errors.New("MCP token must be distinct from the desktop API token")
		}
		s.mcpToken = mcpToken

		mcpMgr := cfg.MCPJobManager
		if mcpMgr == nil {
			tmpDir, derr := os.MkdirTemp("", "wgsextract-mcp-*")
			if derr != nil {
				_ = s.Close()
				return nil, fmt.Errorf("create ephemeral MCP jobs dir: %w", derr)
			}
			_ = os.Chmod(tmpDir, 0o700)
			var cardOverride *bool
			if !cfg.MCPAllowJobs {
				f := false
				cardOverride = &f
			}
			var mcpOpts jobs.ManagerOptions
			if cfg.NativeJobManager != nil {
				mcpOpts = cfg.NativeJobManager.CloneEphemeralOptions(tmpDir, cardOverride)
			} else {
				allowed := []string{}
				if cfg.PreflightAllowed != nil {
					allowed = cloneAllowedRoots(cfg.PreflightAllowed)
				}
				var mcpConfigPath string
				var mcpWorkspaceDir string
				if cfg.ExplicitConfigFile {
					mcpConfigPath = cfg.ConfigFilePath
				} else {
					mcpWorkspaceDir = cfg.WorkspaceDir
					if mcpWorkspaceDir == "" {
						mcpWorkspaceDir = s.activeWorkspaceDir()
					}
				}
				mcpOpts = jobs.ManagerOptions{
					JobsDir:      tmpDir,
					ConfigPath:   mcpConfigPath,
					WorkspaceDir: mcpWorkspaceDir,
					Allowed:      allowed,
					Card:         cardOverride,
				}
			}
			var merr error
			mcpMgr, merr = jobs.NewManager(mcpOpts)
			if merr != nil {
				_ = os.RemoveAll(tmpDir)
				_ = s.Close()
				return nil, fmt.Errorf("init ephemeral MCP job manager: %w", merr)
			}
			s.mcpOwnedManager = mcpMgr
			s.mcpTempDir = tmpDir
		}
		s.bindConfigFingerprint(mcpMgr)
		s.mcpManager = mcpMgr
		if cfg.PreflightAllowed != nil {
			s.baseMCPAllowed = cloneAllowedRoots(cfg.PreflightAllowed)
			s.hasBaseMCPAllowed = true
		} else if mcpMgr != nil {
			s.baseMCPAllowed = cloneAllowedRoots(mcpMgr.Allowed())
			s.hasBaseMCPAllowed = true
		}
		s.mcpHandler = mcp.NewHandler(mcp.Config{
			Manager:         mcpMgr,
			Preflight:       s.preflight,
			OnlineOnlyCheck: cfg.IsOnlineOnlyPath,
			ContextProvider: func() jobs.PreflightContext {
				return s.buildPreflightContext(mcpMgr, true)
			},
			AllowJobs:        cfg.MCPAllowJobs,
			AllowDestructive: cfg.AllowDestructive,
			Version:          cfg.CLIVersion,
			MaxBodyBytes:     cfg.MaxBodyBytes,
			InputTimeout:     cfg.MCPInputTimeout,
		})
	}
	if !cfg.CLIOnly {
		s.remoteListener = NewRemoteListener(RemoteListenerOptions{
			GetDesktopPort:    s.ListenPort,
			Handler:           s.Handler(),
			BindHosts:         cfg.RemoteBindHosts,
			DiscoverAddresses: cfg.DiscoverAddresses,
		})
	}
	s.repairStartupConfigReadOnly()
	return s, nil
}

// Close releases the remote listener, active streams, managed job server, tracked child processes
// (strictly leaving detached opener launches alone), confined file handles, all workspace
// contexts (including retained streams across workspace switches), and idle connections.
func (s *Server) Close() error {
	return s.shutdown(nil, nil)
}

// ShutdownDesktop drains the launcher-facing HTTP server and the caller's job
// managers together with server-owned work. Close alone never takes ownership
// of a supplied manager.
func (s *Server) ShutdownDesktop(httpSrv *http.Server, managers ...*jobs.Manager) error {
	return s.shutdown(httpSrv, managers)
}

func (s *Server) shutdown(httpSrv *http.Server, managers []*jobs.Manager) error {
	s.closeOnce.Do(func() { s.closeErr = s.close(httpSrv, managers) })
	return s.closeErr
}

func (s *Server) close(httpSrv *http.Server, managers []*jobs.Manager) error {
	// Tauri kills the daemon after five seconds. Leave the final second for
	// forced worker termination, persisting interrupted jobs and reaping.
	grace := 5 * time.Second
	if httpSrv != nil {
		grace = 4 * time.Second
	}
	ctx, cancel := context.WithTimeout(context.Background(), grace)
	defer cancel()
	var stopping sync.WaitGroup
	if s.pm != nil {
		stopping.Go(func() {
			// Refuse later launches first: a setup that treats its stopped step as
			// a warning would otherwise start the next one and outlive the daemon.
			if err := s.pm.Shutdown(ctx); err != nil {
				fmt.Fprintf(os.Stderr, "wgsextractd: process shutdown: %v\n", err)
			}
		})
	}
	s.workspaceMu.Lock()
	s.workspaceClosed = true
	s.workspaceMu.Unlock()
	s.serverCancel()
	owned := s.takeOwnedNativeJobsForClose()
	for _, manager := range append(append(owned, s.mcpOwnedManager), managers...) {
		if manager != nil {
			stopping.Go(func() { _ = manager.Close(ctx) })
		}
	}
	if jm := s.currentJobManager(); jm != nil {
		stopping.Go(func() { _ = jm.Close(ctx) })
	}
	if s.remoteListener != nil {
		stopping.Go(s.remoteListener.Stop)
	}
	var firstErr error
	if httpSrv != nil {
		httpCtx, stop := context.WithTimeout(ctx, 3*time.Second)
		firstErr = httpSrv.Shutdown(httpCtx)
		stop()
		if firstErr != nil {
			_ = httpSrv.Close()
		}
	}
	if s.mcpHandler != nil {
		s.mcpHandler.Close()
	}
	if s.libraryScans != nil {
		s.libraryScans.Close()
	}
	if lib := s.currentNativeLibrary(); lib != nil {
		_ = lib.Close()
	}
	if s.comparisonSlot != nil {
		s.comparisonSlot.Close()
	}
	if s.remoteViewer != nil {
		s.remoteViewer.Close()
	}
	if closer, ok := s.cfg.PreflightEvaluator.(interface{ Close() }); ok {
		closer.Close()
	}
	s.sessions.Close()
	stopping.Wait()
	if s.mcpTempDir != "" {
		_ = os.RemoveAll(s.mcpTempDir)
	}
	s.transport.CloseIdleConnections()
	if tr, ok := s.pickerClient.Transport.(*http.Transport); ok {
		tr.CloseIdleConnections()
	}

	for _, r := range []*confined.Reader{s.nextRoot, s.classicWebRoot, s.classicDist} {
		if err := r.Close(); err != nil && firstErr == nil {
			firstErr = err
		}
	}
	return firstErr
}

// SetListenPort updates the desktop loopback listener port once an OS-assigned (:0) listener binds.
func (s *Server) SetListenPort(port int) {
	s.listenPort.Store(int64(port))
}

// ListenPort returns the configured or bound desktop loopback listener port.
func (s *Server) ListenPort() int {
	return int(s.listenPort.Load())
}

// MCPToken returns the dedicated per-launch bearer token for /mcp (empty when MCP is disabled).
func (s *Server) MCPToken() string {
	return s.mcpToken
}

// MCPJobManager returns the isolated ephemeral JobManager backing /mcp (nil when MCP is disabled).
func (s *Server) MCPJobManager() *jobs.Manager {
	return s.mcpManager
}

func (s *Server) currentJobManager() *jobserver.Manager {
	s.jobMgrMu.RLock()
	defer s.jobMgrMu.RUnlock()
	return s.jobMgr
}

func (s *Server) setJobManager(mgr *jobserver.Manager) {
	if mgr != nil {
		mgr.SetOnExit(s.onManagedJobServerExit)
	}
	s.jobMgrMu.Lock()
	s.jobMgr = mgr
	s.jobMgrMu.Unlock()
}

// publishWorkspaceLocked installs a fresh generation under workspaceMu (or
// before New exposes the server). Supply the old gate only to preserve it.
// Run the returned cancellation after dropping workspaceMu.
func (s *Server) publishWorkspaceLocked(next workspaceSnapshot, force bool) (uint64, context.CancelFunc) {
	old := s.workspace
	next.generation = 1
	if old != nil {
		next.generation = old.generation + 1
	}
	if next.admissionGate == nil {
		next.admissionGate = make(chan struct{}, 1)
	}
	s.workspace = newWorkspaceGeneration(s.serverCtx, next)
	if old == nil {
		return next.generation, nil
	}
	return next.generation, old.retire(force)
}

// onManagedJobServerExit invalidates the matching workspace generation immediately when
// a managed job server exits so no subsequent or in-flight request can send the dead bearer
// token to a reused loopback port.
func (s *Server) onManagedJobServerExit(exitedAddr *jobserver.Address) {
	s.workspaceMu.Lock()
	shouldClear := false
	if exitedAddr != nil && exitedAddr.BaseURL != nil && s.workspace.upstream != nil {
		if s.workspace.upstream.String() == exitedAddr.BaseURL.String() && s.workspace.upstreamToken == exitedAddr.Token {
			shouldClear = true
		}
	} else if exitedAddr == nil && s.workspace.managed && s.workspace.upstream != nil {
		shouldClear = true
	}
	var prevCancel context.CancelFunc
	if shouldClear {
		_, prevCancel = s.publishWorkspaceLocked(workspaceSnapshot{
			nativeJobs:    s.workspace.nativeJobs,
			nativeLibrary: s.workspace.nativeLibrary,
		}, true)
	}
	s.workspaceMu.Unlock()
	if prevCancel != nil {
		prevCancel()
	}
	if s.libraryScans != nil {
		s.libraryScans.InvalidateWorkspace()
	}
	s.invalidateReferencesCache()
	s.invalidateToolsCache()
}

func (s *Server) newManagedJobServerForBundle(bundleRoot string, manifest *runner.BundleManifest) *jobserver.Manager {
	if bundleRoot == "" || manifest == nil || manifest.JobServer == nil || strings.TrimSpace(manifest.JobServer.Command.Executable) == "" {
		return nil
	}
	startupTimeout := time.Duration(manifest.JobServer.StartupTimeoutSeconds * float64(time.Second))
	mgr := jobserver.NewManager(jobserver.Options{
		Spec: jobserver.Spec{
			Command:        manifest.JobServer.Command,
			StartupTimeout: startupTimeout,
		},
		BundleRoot:     bundleRoot,
		UsersWorkspace: s.activeWorkspaceDir(),
		AppDataDir:     s.cfg.AppSupportDir,
		ProcessManager: s.pm,
		// Local desktop launches allow confirmed removals directly; lab originals
		// stay hard-protected (403 lab_file_protected) and remote sessions stay read-only (#2652).
		ReadAllowRemovals: func(_ context.Context) (bool, error) {
			return true, nil
		},
		OnExit: s.onManagedJobServerExit,
	})
	return mgr
}

// ServerContext returns the server's lifecycle context, canceled on Close().
func (s *Server) ServerContext() context.Context {
	return s.serverCtx
}

// EnsureManagedJobServer ensures the initial bundle's managed job server is started
// and publishes its loopback address into the active workspace snapshot.
func (s *Server) EnsureManagedJobServer(ctx context.Context) (*jobserver.Address, error) {
	return s.ensureManagedJobServerForGen(ctx, 0)
}

// ensureManagedJobServerForGen ensures the active bundle's managed job server is started
// and installs its fresh address & token ONLY if expectedBundleGen still matches.
func (s *Server) ensureManagedJobServerForGen(ctx context.Context, expectedBundleGen int64) (*jobserver.Address, error) {
	jm := s.currentJobManager()
	if jm == nil {
		return nil, jobserver.ErrJobServerUnavailable
	}
	addr, err := jm.EnsureStarted(ctx)
	if err != nil {
		return nil, err
	}
	return s.publishManagedJobServer(jm, addr, expectedBundleGen)
}

func (s *Server) publishManagedJobServer(jm *jobserver.Manager, addr *jobserver.Address, expectedBundleGen int64) (*jobserver.Address, error) {
	if addr == nil || addr.BaseURL == nil || addr.Token == "" {
		return nil, jobserver.ErrJobServerUnavailable
	}
	// A bundle switch must mark setupContextChanging before stopping the
	// manager, so keep the generation pinned through the workspace swap.
	s.bundleMu.RLock()
	if s.setupContextChanging || s.bundleGeneration != expectedBundleGen || s.currentJobManager() != jm {
		s.bundleMu.RUnlock()
		_ = jm.Stop(context.Background(), addr)
		return nil, jobserver.ErrJobServerStopping
	}
	gen, err := s.updateWorkspaceManaged(addr.BaseURL, addr.Token, true, false)
	s.bundleMu.RUnlock()
	if err != nil {
		return nil, err
	}
	v := addr.DestructiveAllowed
	s.restartStateMu.Lock()
	s.activeDestructiveAllowed = &v
	s.restartStateMu.Unlock()
	s.publishNativeDestructiveIfGen(gen, v)
	return addr, nil
}

func (s *Server) updateWorkspaceManaged(newUpstream *url.URL, newUpstreamToken string, managed, cancelExistingStreams bool) (uint64, error) {
	var validated *url.URL
	token := strings.TrimSpace(newUpstreamToken)
	if newUpstream != nil {
		u, err := ValidateLocalJobServerURL(newUpstream)
		if err != nil {
			return 0, fmt.Errorf("invalid upstream URL: %w", err)
		}
		if token == "" {
			return 0, errors.New("upstream bearer token is required when upstream URL is configured")
		}
		validated = u
	}

	s.workspaceMu.Lock()
	gen, prevCancel := s.publishWorkspaceLocked(workspaceSnapshot{
		upstream:      validated,
		upstreamToken: token,
		managed:       managed && validated != nil,
		nativeJobs:    s.workspace.nativeJobs,
		nativeLibrary: s.workspace.nativeLibrary,
	}, cancelExistingStreams)
	s.workspaceMu.Unlock()

	if prevCancel != nil {
		prevCancel()
	}
	if s.libraryScans != nil {
		s.libraryScans.InvalidateWorkspace()
	}
	s.invalidateReferencesCache()
	s.invalidateToolsCache()
	return gen, nil
}

// UpdateWorkspace replaces the upstream address and token. A forced swap
// cancels the previous generation immediately; otherwise its last owner
// cancels it. Server shutdown cancels all generations, including live streams.
func (s *Server) UpdateWorkspace(newUpstream *url.URL, newUpstreamToken string, cancelExistingStreams bool) (uint64, error) {
	return s.updateWorkspaceManaged(newUpstream, newUpstreamToken, false, cancelExistingStreams)
}

// UpdateNativeJobManager atomically updates the workspace's native Go JobManager and advances
// workspace generation, cancelling existing workspace-bound streams when cancelExistingStreams is true.
func (s *Server) UpdateNativeJobManager(newManager *jobs.Manager, cancelExistingStreams bool) uint64 {
	s.bindConfigFingerprint(newManager)
	s.workspaceMu.Lock()
	next := s.workspace.workspaceSnapshot
	next.nativeJobs = newManager
	next.admissionGate = nil
	gen, prevCancel := s.publishWorkspaceLocked(next, cancelExistingStreams)
	s.workspaceMu.Unlock()

	if prevCancel != nil {
		prevCancel()
	}
	if next.nativeLibrary != nil {
		next.nativeLibrary.Invalidate()
	}
	if s.libraryScans != nil {
		s.libraryScans.InvalidateWorkspace()
	}
	s.invalidateReferencesCache()
	s.invalidateToolsCache()
	return gen
}

// UpdateNativeLibrary atomically updates the workspace's native Go library.Service and
// invalidates its cache immediately.
func (s *Server) UpdateNativeLibrary(newLib *library.Service) uint64 {
	s.workspaceMu.Lock()
	next := s.workspace.workspaceSnapshot
	next.nativeLibrary = newLib
	gen, prevCancel := s.publishWorkspaceLocked(next, true)
	s.workspaceMu.Unlock()
	if prevCancel != nil {
		prevCancel()
	}
	if newLib != nil {
		newLib.Invalidate()
	}
	if s.libraryScans != nil {
		s.libraryScans.InvalidateWorkspace()
	}
	s.invalidateReferencesCache()
	s.invalidateToolsCache()
	return gen
}

// Detach the job manager in the same generation change as the library and upstream.
func (s *Server) detachWorkspaceForMove() uint64 {
	s.workspaceMu.Lock()
	gen, prevCancel := s.publishWorkspaceLocked(workspaceSnapshot{}, true)
	s.workspaceMu.Unlock()

	if prevCancel != nil {
		prevCancel()
	}
	if s.libraryScans != nil {
		s.libraryScans.InvalidateWorkspace()
	}
	s.invalidateReferencesCache()
	s.invalidateToolsCache()
	return gen
}

func (s *Server) rebindNativeServices(mgr *jobs.Manager, lib *library.Service) error {
	s.bindConfigFingerprint(mgr)
	s.workspaceMu.Lock()
	if s.nativeJobsClosing {
		s.workspaceMu.Unlock()
		return context.Canceled
	}
	if s.ownedNativeJobs == nil {
		s.ownedNativeJobs = make(map[*jobs.Manager]struct{})
	}
	s.ownedNativeJobs[mgr] = struct{}{}
	next := s.workspace.workspaceSnapshot
	next.nativeJobs = mgr
	next.nativeLibrary = lib
	_, prevCancel := s.publishWorkspaceLocked(next, true)
	s.workspaceMu.Unlock()
	if prevCancel != nil {
		prevCancel()
	}
	if s.libraryScans != nil {
		s.libraryScans.InvalidateWorkspace()
	}
	s.invalidateReferencesCache()
	s.invalidateToolsCache()
	return nil
}

// publishNativeAllowedRootsIfGen publishes authoritative allowed roots to nativeLibrary
// and nativeJobs only if the workspace generation still matches expectedGen.
func (s *Server) publishNativeAllowedRootsIfGen(expectedGen uint64, roots []string) bool {
	// jobRestartMu orders publishers. Never hold workspaceMu while a library
	// setter waits for an import: the import checks the workspace generation.
	merged := s.mergeConfiguredDataRoots(roots)
	owner, leaseErr := s.acquireWorkspace()
	if leaseErr != nil {
		return false
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	if ws.generation != expectedGen {
		return false
	}
	lib := ws.nativeLibrary
	mgr := ws.nativeJobs
	baseCopy := cloneAllowedRoots(roots)
	s.restartStateMu.Lock()
	s.dynamicBaseAllowed = baseCopy
	s.hasDynamicBaseAllowed = true
	s.restartStateMu.Unlock()
	if lib != nil {
		lib.SetAllowedRoots(roots)
	}
	if mgr != nil {
		mgr.SetAllowed(merged)
	}
	if s.mcpManager != nil && s.mcpManager != mgr {
		s.mcpManager.SetAllowed(merged)
	}
	return lib != nil || mgr != nil || s.mcpManager != nil
}

// refreshNativeJobAllowedRoots recomputes the live job manager's and MCP
// manager's effective allowed roots from each manager's own base permissions
// plus current effective config data roots (preserving nil vs non-nil empty).
func (s *Server) refreshNativeJobAllowedRoots() {
	s.jobRestartMu.Lock()
	defer s.jobRestartMu.Unlock()
	owner, leaseErr := s.acquireWorkspace()
	if leaseErr != nil {
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	var nativeRoots, mcpRoots []string
	if ws.nativeJobs != nil {
		nativeRoots = s.effectiveNativeAllowedRoots(ws)
	}
	if s.mcpManager != nil && s.mcpManager != ws.nativeJobs {
		mcpRoots = s.effectiveMCPAllowedRoots(ws)
	}
	s.workspaceMu.RLock()
	defer s.workspaceMu.RUnlock()
	if s.workspace.generation != ws.generation {
		return
	}
	if ws.nativeJobs != nil {
		ws.nativeJobs.SetAllowed(nativeRoots)
	}
	if s.mcpManager != nil && s.mcpManager != ws.nativeJobs {
		s.mcpManager.SetAllowed(mcpRoots)
	}
}

// publishNativeDestructiveIfGen publishes the effective destructive-mode policy to nativeLibrary
// only if the workspace generation still matches expectedGen.
func (s *Server) publishNativeDestructiveIfGen(expectedGen uint64, allowed bool) bool {
	// Managed startup also publishes this setting outside jobRestartMu.
	s.destructivePublishMu.Lock()
	defer s.destructivePublishMu.Unlock()
	owner, leaseErr := s.acquireWorkspace()
	if leaseErr != nil {
		return false
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	if ws.generation != expectedGen || ws.nativeLibrary == nil {
		return false
	}
	ws.nativeLibrary.SetAllowDestructive(allowed)
	return true
}

// Acquisition and publication both lock workspaceMu before the generation.
// The lease itself does not hold workspaceMu or need it for release.
func (s *Server) acquireWorkspace() (*workspaceLease, error) {
	s.workspaceMu.RLock()
	defer s.workspaceMu.RUnlock()
	if s.workspaceClosed || s.workspace == nil {
		return nil, errWorkspaceLeaseClosed
	}
	return s.workspace.acquire()
}

func workspaceUnavailable() *auth.HTTPError {
	return &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "stopping", Message: "The server is stopping."}
}

// A forced publication schedules cancellation even with a live owner.
// Shutdown instead cancels the parent context without retiring the generation.
func (l *workspaceLease) retainForWork() (*workspaceLease, *auth.HTTPError) {
	producer, err := l.Retain()
	if err == nil {
		return producer, nil
	}
	g := l.generation
	g.mu.Lock()
	forced := g.cancellationScheduled
	g.mu.Unlock()
	if forced {
		return nil, &auth.HTTPError{Status: http.StatusConflict, Code: "workspace_changed", Message: "The job server changed. Refresh and try again."}
	}
	return nil, workspaceUnavailable()
}

// A nil lease means the error response has already been written. Native
// dispatchers must report the request handled rather than falling through.
func (s *Server) acquireRequestWorkspace(w http.ResponseWriter, jobServerErrorShape bool) *workspaceLease {
	owner, err := s.acquireWorkspace()
	if err != nil {
		writeHTTPError(w, workspaceUnavailable(), jobServerErrorShape)
		return nil
	}
	return owner
}

// MCP and desktop settings only need the independently managed service pointer.
func (s *Server) currentNativeLibrary() *library.Service {
	s.workspaceMu.RLock()
	defer s.workspaceMu.RUnlock()
	if s.workspace == nil {
		return nil
	}
	return s.workspace.nativeLibrary
}

func (s *Server) currentWorkspaceGen() uint64 {
	s.workspaceMu.RLock()
	defer s.workspaceMu.RUnlock()
	if s.workspace == nil {
		return 0
	}
	return s.workspace.generation
}

func (s *Server) isCurrentWorkspace(gen uint64) bool {
	return s.currentWorkspaceGen() == gen
}

func (s *Server) swapWorkspaceIfGeneration(expectedGen uint64, newUpstream *url.URL, newUpstreamToken string, cancelExistingStreams bool) (uint64, bool, error) {
	var validated *url.URL
	token := strings.TrimSpace(newUpstreamToken)
	if newUpstream != nil {
		u, err := ValidateLocalJobServerURL(newUpstream)
		if err != nil {
			return 0, false, fmt.Errorf("invalid upstream URL: %w", err)
		}
		if token == "" {
			return 0, false, errors.New("upstream bearer token is required when upstream URL is configured")
		}
		validated = u
	}

	s.workspaceMu.Lock()
	if s.workspace.generation != expectedGen {
		s.workspaceMu.Unlock()
		return 0, false, nil
	}
	gen, prevCancel := s.publishWorkspaceLocked(workspaceSnapshot{
		upstream:      validated,
		upstreamToken: token,
		managed:       s.currentJobManager() != nil && validated != nil,
		nativeJobs:    s.workspace.nativeJobs,
		nativeLibrary: s.workspace.nativeLibrary,
	}, cancelExistingStreams)
	s.workspaceMu.Unlock()

	if prevCancel != nil {
		prevCancel()
	}
	s.invalidateReferencesCache()
	s.invalidateToolsCache()
	return gen, true, nil
}

func (s *Server) acquireResultReader(gen uint64) func() {
	s.resultReadersMu.Lock()
	s.resultReaders[gen]++
	s.resultReadersMu.Unlock()
	var once sync.Once
	return func() {
		once.Do(func() {
			s.resultReadersMu.Lock()
			if s.resultReaders[gen] <= 1 {
				delete(s.resultReaders, gen)
			} else {
				s.resultReaders[gen]--
			}
			s.resultReadersCond.Broadcast()
			s.resultReadersMu.Unlock()
		})
	}
}

func (s *Server) waitForResultReaders(ctx context.Context, gen uint64, timeout time.Duration) bool {
	if timeout <= 0 {
		timeout = 2 * time.Second
	}
	deadline := time.Now().Add(timeout)
	done := make(chan struct{})
	go func() {
		timer := time.NewTimer(timeout)
		defer timer.Stop()
		select {
		case <-timer.C:
		case <-ctx.Done():
		case <-done:
			return
		}
		s.resultReadersMu.Lock()
		s.resultReadersCond.Broadcast()
		s.resultReadersMu.Unlock()
	}()
	defer close(done)

	s.resultReadersMu.Lock()
	defer s.resultReadersMu.Unlock()
	notified := false
	for s.resultReaders[gen] > 0 {
		if ctx.Err() != nil || !time.Now().Before(deadline) {
			return false
		}
		if !notified && s.onResultReaderWait != nil {
			notified = true
			s.onResultReaderWait(gen)
		}
		s.resultReadersCond.Wait()
	}
	return true
}

// Handler returns the root http.Handler used by both the desktop and optional remote listeners.
func (s *Server) Handler() http.Handler {
	return http.HandlerFunc(s.serveHTTP)
}

func (s *Server) serveHTTP(w http.ResponseWriter, r *http.Request) {
	w, r = wrapEarlyErrorBodyDrain(w, r)
	auth.ApplySecurityHeaders(w)

	pathname := r.URL.Path
	method := r.Method
	listenPort := auth.LocalPortFromRequest(r, s.ListenPort())
	remoteListenerReq := auth.IsRemoteListenerRequest(r)
	if s.cfg.CLIOnly {
		s.serveCLIOnlyHTTP(w, r, listenPort, remoteListenerReq)
		return
	}
	jobServerReq := auth.IsJobServerBridgePath(pathname)

	// Health endpoint requires valid Host header (preventing DNS rebinding) but no API token.
	if pathname == "/healthz" {
		if !s.hostAllowed(r, listenPort, remoteListenerReq, false) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Request host is not allowed.", Code: "bad_host"}, false)
			return
		}
		if method != http.MethodGet && method != http.MethodHead {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "Method not allowed."})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
		return
	}

	// Native MCP Streamable HTTP JSON-RPC endpoint (strictly loopback-only, Bearer token auth).
	if pathname == "/mcp" {
		s.handleMCP(w, r, listenPort, remoteListenerReq)
		return
	}

	localDesktop := auth.IsLocalDesktopRequest(r, listenPort)
	suppliedToken := r.Header.Get(auth.APITokenHeader)
	desktopAuthenticated := localDesktop &&
		suppliedToken != "" && auth.ValidAPIToken(suppliedToken, s.cfg.APIToken)

	trustedDesktop := auth.IsTrustedDesktopRequest(r, listenPort)
	needsRemoteConfig := !trustedDesktop || strings.HasPrefix(pathname, "/api/remote-access/")
	var remoteConfig auth.RemoteAccessConfig
	if needsRemoteConfig {
		var err error
		remoteConfig, err = s.loadRemoteAccessState()
		if err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read remote access settings.", Code: "config_read_failed"}, jobServerReq)
			return
		}
	}

	suppressedBeforeAuth := s.isRemoteAccessSuppressed()
	if needsRemoteConfig && (!remoteConfig.Enabled || remoteConfig.PasswordHash == "" || suppressedBeforeAuth) {
		s.sessions.DestroyActiveStreams()
	}

	// Exact #2647 boundary: ONLY authenticate session cookies on non-desktop traffic
	// (remote listener, forwarded headers, or non-loopback). Direct loopback desktop
	// requests never use a port-shared session cookie for authorization except in /logout.
	var remoteSession *auth.SessionSummary
	if !desktopAuthenticated && !suppressedBeforeAuth && remoteConfig.Enabled && remoteConfig.PasswordHash != "" && auth.HasRemoteSessionCookie(r, listenPort) {
		if sess, ok := s.sessions.AuthenticateCookieHeader(auth.CookieHeaderValue(r), auth.PasswordFingerprint(remoteConfig.PasswordHash), auth.IsHTTPSRequest(r)); ok {
			remoteSession = &sess
		}
	}

	suppressed := s.isRemoteAccessSuppressed()
	if needsRemoteConfig && suppressed {
		s.sessions.DestroyActiveStreams()
		remoteSession = nil
	}

	authInfo := requestAuthInfo{
		desktopAuthenticated: desktopAuthenticated,
		remoteSession:        remoteSession,
		config:               remoteConfig,
		listenPort:           listenPort,
		isRemoteListener:     remoteListenerReq,
	}

	allowPublicAuth := isPublicAuthRoute(method, pathname)

	hostnames := s.scopedHostnames(r, listenPort, remoteListenerReq, remoteConfig.Enabled)
	if guardErr := auth.GuardRequest(r, pathname, auth.GuardOptions{
		APIToken:               s.cfg.APIToken,
		ListenPort:             listenPort,
		Hostnames:              hostnames,
		AllowNavigation:        func() bool { return localDesktop && s.hasFileNavigationGrant(r, pathname, "") },
		AllowPublicAuth:        allowPublicAuth,
		RemoteSession:          remoteSession,
		RemoteAccessSuppressed: suppressed,
	}); guardErr != nil {
		writeHTTPError(w, guardErr, jobServerReq)
		return
	}

	// Track open remote-session responses (including SSE streams) atomically against
	// suppression and session expiry so revocation, logout, disable, rollback suppression,
	// or expiry closes them immediately.
	req := r
	if remoteSession != nil && pathname != "/api/remote-access/logout" {
		streamCtx, streamCancel := context.WithCancel(r.Context())
		expectedFP := ""
		if remoteConfig.PasswordHash != "" {
			expectedFP = auth.PasswordFingerprint(remoteConfig.PasswordHash)
		}
		rel, wasSuppressed, ok := s.sessions.TrackStream(remoteSession.ID, expectedFP, streamCancel)
		if !ok {
			streamCancel()
			if wasSuppressed {
				writeHTTPError(w, auth.RemoteAccessSuppressedError(), jobServerReq)
			} else {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Missing or invalid API token.", Code: "unauthorized"}, jobServerReq)
			}
			return
		}
		defer func() {
			rel()
			streamCancel()
		}()
		req = r.WithContext(streamCtx)
	}

	if byMethod, knownPath := desktopExactAPIRouteIndex[pathname]; knownPath {
		if route, ok := byMethod[method]; ok {
			route.handler(s, w, req, authInfo)
			return
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, false)
		return
	}

	switch {
	case pathname == "/api/next/working-copies" || nextWorkingCopyRe.MatchString(pathname):
		s.handleNativeNextWorkingCopies(w, req, authInfo)
	case strings.HasPrefix(pathname, "/viewer-remote-data/"):
		s.handleViewerRemoteData(w, req, authInfo)
	case strings.HasPrefix(pathname, "/viewer-data/"):
		s.handleViewerLocalData(w, req, authInfo)
	case strings.HasPrefix(pathname, "/viewer-cfasta/"):
		s.handleViewerCfastaSlice(w, req, authInfo)
	case isNextFilesRoute(pathname):
		s.handleNextFiles(w, req, authInfo)
	case isNextJobRoute(pathname):
		s.handleNextJobs(w, req, authInfo)
	case jobServerReq:
		s.handleV1Proxy(w, req, authInfo)
	case isNextProxyPath(pathname):
		s.handleNextProxy(w, req, authInfo)
	case method == http.MethodGet || method == http.MethodHead:
		if s.handleAssets(w, req, authInfo, method == http.MethodHead) {
			return
		}
		if strings.HasPrefix(pathname, "/api/") {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
			return
		}
		writeNotFound(w)
	default:
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
	}
}

type apiRouteHandler func(s *Server, w http.ResponseWriter, r *http.Request, info requestAuthInfo)

type apiRoute struct {
	method     string
	path       string
	handler    apiRouteHandler
	publicAuth bool
}

// desktopExactAPIRoutes is the single canonical registration table for exact desktop API
// routes. Both HTTP dispatch and 404/405 decisions are derived from this list.
var desktopExactAPIRoutes = []apiRoute{
	{method: http.MethodGet, path: "/api/remote-access/status", handler: (*Server).handleRemoteStatus, publicAuth: true},
	{method: http.MethodGet, path: "/api/locales", handler: (*Server).handleLocales},
	{method: http.MethodGet, path: "/api/manifest", handler: (*Server).handleManifest},
	{method: http.MethodGet, path: "/api/network-settings", handler: (*Server).handleNetworkSettingsGet},
	{method: http.MethodPost, path: "/api/remote-access/login", handler: (*Server).handleRemoteLogin, publicAuth: true},
	{method: http.MethodPost, path: "/api/remote-access/logout", handler: (*Server).handleRemoteLogout, publicAuth: true},
	{method: http.MethodPost, path: "/api/remote-access/config", handler: (*Server).handleRemoteConfig},
	{method: http.MethodPost, path: "/api/remote-access/sessions/revoke", handler: (*Server).handleRemoteRevoke},
	{method: http.MethodPost, path: "/api/path/pick", handler: (*Server).handlePathPick},
	{method: http.MethodPost, path: "/api/shutdown", handler: (*Server).handleShutdown},
	{method: http.MethodPost, path: "/api/result/open", handler: (*Server).handleResultOpen},
	{method: http.MethodPost, path: "/api/result/card", handler: (*Server).handleResultCard},
	{method: http.MethodPost, path: "/api/jobs/result-card", handler: (*Server).handleJobsResultCard},
	{method: http.MethodPost, path: "/api/docs/open", handler: (*Server).handleDocsOpen},
	{method: http.MethodPost, path: "/api/next/docs/link", handler: (*Server).handleNextDocsLink},
	{method: http.MethodPost, path: "/api/certification/open", handler: (*Server).handleCertificationOpen},
	{method: http.MethodPost, path: "/api/gene/iobio/open", handler: (*Server).handleGeneIobioOpen},
	{method: http.MethodGet, path: "/api/gene/suggest", handler: (*Server).handleGeneSuggest},
	{method: http.MethodPost, path: "/api/gene/fix", handler: (*Server).handleGeneFix},
	{method: http.MethodPost, path: "/api/viewer/install", handler: (*Server).handleViewerInstall},
	{method: http.MethodPost, path: "/api/gene/open", handler: (*Server).handleGeneOpen},
	{method: http.MethodPost, path: "/api/gene/prerequisites", handler: (*Server).handleGenePrerequisites},
	{method: http.MethodPost, path: "/api/gene/prerequisites/install/stream", handler: (*Server).handleGenePrerequisitesInstallStream},
	{method: http.MethodPost, path: "/api/prerequisites", handler: (*Server).handlePrerequisites},
	{method: http.MethodPost, path: "/api/prerequisites/install/stream", handler: (*Server).handlePrerequisitesInstallStream},
	{method: http.MethodPost, path: "/api/classic/problem-report/preview", handler: (*Server).handleClassicProblemReportPreview},
	{method: http.MethodPost, path: "/api/classic/problem-report/open", handler: (*Server).handleClassicProblemReportOpen},
	{method: http.MethodPost, path: "/api/next/problem-report/preview", handler: (*Server).handleNextProblemReportPreview},
	{method: http.MethodPost, path: "/api/next/problem-report/open", handler: (*Server).handleNextProblemReportOpen},
	{method: http.MethodPost, path: "/api/next/references", handler: (*Server).handleNextReferences},
	{method: http.MethodPost, path: "/api/next/references/folders/create", handler: (*Server).handleNextReferencesFoldersCreate},
	{method: http.MethodPost, path: "/api/next/references/examples", handler: (*Server).handleNextReferencesExamples},
	{method: http.MethodPost, path: "/api/next/references/download", handler: (*Server).handleNextReferencesDownload},
	{method: http.MethodPost, path: "/api/next/references/resource", handler: (*Server).handleNextReferencesResource},
	{method: http.MethodPost, path: "/api/next/references/check", handler: (*Server).handleNextReferencesCheck},
	{method: http.MethodPost, path: "/api/next/references/remove", handler: (*Server).handleNextReferencesRemove},
	{method: http.MethodPost, path: "/api/open-bundle-workspace", handler: (*Server).handleOpenBundleWorkspace},
	{method: http.MethodPost, path: "/api/workspace-location/move", handler: (*Server).handleWorkspaceMove},
	{method: http.MethodPost, path: "/api/datasource", handler: (*Server).handleDataSource},
	{method: http.MethodPost, path: "/api/existing-output", handler: (*Server).handleExistingOutput},
	{method: http.MethodPost, path: "/api/action-status", handler: (*Server).handleActionStatus},
	{method: http.MethodPost, path: "/api/run/stream", handler: (*Server).handleRunStream},
	{method: http.MethodPost, path: "/api/run/stop", handler: (*Server).handleRunStop},
	{method: http.MethodPost, path: "/api/run/detach", handler: (*Server).handleRunDetach},
	{method: http.MethodPost, path: "/api/precheck", handler: (*Server).handlePrecheck},
	{method: http.MethodPost, path: "/api/file-state", handler: (*Server).handleFileState},
	{method: http.MethodPost, path: "/api/bundle/load", handler: (*Server).handleBundleLoad},
	{method: http.MethodPost, path: "/api/data-catalog/refresh", handler: (*Server).handleDataCatalogRefresh},
	{method: http.MethodPost, path: "/api/network-settings", handler: (*Server).handleNetworkSettingsSave},
	{method: http.MethodPost, path: "/api/state/save", handler: (*Server).handleStateSave},
	{method: http.MethodPost, path: "/api/config/load", handler: (*Server).handleConfigLoad},
	{method: http.MethodPost, path: "/api/config/save", handler: (*Server).handleConfigSave},
	{method: http.MethodPost, path: "/api/setup/stream", handler: (*Server).handleSetupStream},
	{method: http.MethodPost, path: "/api/uninstall/stream", handler: (*Server).handleUninstallStream},
	{method: http.MethodPost, path: "/api/setup/report-problem", handler: (*Server).handleSetupReportProblem},
	{method: http.MethodPost, path: "/api/next/setup", handler: (*Server).handleNextSetup},
	{method: http.MethodPost, path: "/api/next/setup/tool/stream", handler: (*Server).handleNextSetupToolStream},
	{method: http.MethodPost, path: "/api/next/setup/job-server", handler: (*Server).handleNextSetupJobServer},
	{method: http.MethodPost, path: "/api/next/settings", handler: (*Server).handleNextSettings},
	{method: http.MethodPost, path: "/api/next/settings/save", handler: (*Server).handleNextSettingsSave},
	{method: http.MethodPost, path: "/api/next/settings/allowed-roots", handler: (*Server).handleNextAllowedRoots},
	{method: http.MethodPost, path: "/api/next/tools", handler: (*Server).handleNextTools},
	{method: http.MethodPost, path: "/api/ui-preference", handler: (*Server).handleUIPreference},
	{method: http.MethodPost, path: "/api/storage/summary", handler: (*Server).handleStorageSummary},
	{method: http.MethodPost, path: "/api/next/settings/storage", handler: (*Server).handleNextStorage},
	{method: http.MethodPost, path: "/api/next/library/picker-match", handler: (*Server).handleLibraryPickerMatch},
	{method: http.MethodPost, path: "/api/next/library/outputs/delete", handler: (*Server).handleNativeNextLibraryOutputsDelete},
	{method: http.MethodPost, path: "/api/viewer/open", handler: (*Server).handleViewerOpen},
	{method: http.MethodPost, path: "/api/viewer/open-context", handler: (*Server).handleViewerOpenContext},
	{method: http.MethodPost, path: "/api/viewer/check", handler: (*Server).handleViewerCheck},
	{method: http.MethodPost, path: "/api/viewer/close", handler: (*Server).handleViewerClose},
	{method: http.MethodPost, path: "/api/viewer/rsid", handler: (*Server).handleViewerRsid},
	{method: http.MethodPost, path: "/api/viewer/library-tracks", handler: (*Server).handleViewerLibraryTracks},
	{method: http.MethodPost, path: "/api/viewer/add-track", handler: (*Server).handleViewerAddTrack},
	{method: http.MethodPost, path: "/api/viewer/remote/status", handler: (*Server).handleViewerRemoteStatus},
	{method: http.MethodPost, path: "/api/viewer/remote/import", handler: (*Server).handleViewerRemoteImport},
	{method: http.MethodPost, path: "/api/viewer/remote/forget", handler: (*Server).handleViewerRemoteForget},
	{method: http.MethodPost, path: "/api/viewer/remote/open", handler: (*Server).handleViewerRemoteOpen},
}

var desktopExactAPIRouteIndex = buildDesktopExactAPIRouteIndex(desktopExactAPIRoutes)

func buildDesktopExactAPIRouteIndex(routes []apiRoute) map[string]map[string]apiRoute {
	idx := make(map[string]map[string]apiRoute, len(routes))
	for _, rt := range routes {
		if rt.method == "" || rt.path == "" || rt.handler == nil {
			panic(fmt.Sprintf("invalid desktop API route registration: %+v", rt))
		}
		byMethod := idx[rt.path]
		if byMethod == nil {
			byMethod = make(map[string]apiRoute, 1)
			idx[rt.path] = byMethod
		}
		if _, dup := byMethod[rt.method]; dup {
			panic(fmt.Sprintf("duplicate desktop API route: %s %s", rt.method, rt.path))
		}
		byMethod[rt.method] = rt
	}
	return idx
}

func isPublicAuthRoute(method, pathname string) bool {
	if byMethod, ok := desktopExactAPIRouteIndex[pathname]; ok {
		if rt, ok := byMethod[method]; ok {
			return rt.publicAuth
		}
	}
	return false
}

func (s *Server) serveCLIOnlyHTTP(w http.ResponseWriter, r *http.Request, listenPort int, remoteListenerReq bool) {
	pathname := r.URL.Path
	method := r.Method
	jobServerReq := auth.IsJobServerBridgePath(pathname)

	// CLI-only mode is strictly loopback-only: refuse remote-listener, proxy-forwarded,
	// and non-loopback peer traffic before evaluating any route or token.
	if remoteListenerReq || auth.HasForwardedHeaders(r) || !auth.IsLoopbackRemoteAddr(r.RemoteAddr) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Request host is not allowed.", Code: "bad_host"}, jobServerReq)
		return
	}

	if pathname == "/mcp" {
		s.handleMCP(w, r, listenPort, remoteListenerReq)
		return
	}

	for _, hdr := range []string{"Host", "Origin", "Authorization", "Content-Type", "Expect"} {
		if len(r.Header.Values(hdr)) > 1 {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Duplicate request headers are refused.", Code: "bad_headers"}, jobServerReq)
			return
		}
	}

	allowedHosts := auth.AllowedHosts(r, listenPort, nil)
	hostLower := strings.ToLower(r.Host)
	if _, ok := allowedHosts[hostLower]; !ok || !auth.IsLocalDesktopRequest(r, listenPort) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Request host is not allowed.", Code: "bad_host"}, jobServerReq)
		return
	}

	if origin := r.Header.Get("Origin"); origin != "" {
		originLower := strings.ToLower(origin)
		if _, ok := allowedHosts[strings.TrimPrefix(originLower, "http://")]; !strings.HasPrefix(originLower, "http://") || !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Cross-origin requests are not allowed.", Code: "bad_origin"}, jobServerReq)
			return
		}
	}

	if pathname == "/healthz" {
		if method != http.MethodGet && method != http.MethodHead {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "Method not allowed."})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
		return
	}

	v1Enabled := s.cfg.NativeJobManager != nil || s.cfg.NativeLibrary != nil
	if !v1Enabled || !jobServerReq {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, jobServerReq)
		return
	}

	if pathname == "/v1/health" {
		if method != http.MethodGet && method != http.MethodHead {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, true)
			return
		}
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
			return
		}
		writeJSON(w, http.StatusOK, Health{OK: true, Version: s.cfg.CLIVersion})
		return
	}

	// Authenticate /v1 strictly with Authorization: Bearer <token> (never X-GFC-Token or cookies).
	if !validMCPBearerToken(r.Header.Get("Authorization"), s.cfg.APIToken) {
		w.Header().Set("WWW-Authenticate", "Bearer")
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusUnauthorized, Message: "Send 'Authorization: Bearer <token>'.", Code: "unauthorized"}, true)
		return
	}

	if method == http.MethodPost || (method == http.MethodPut && v1LibraryPersonPhotoRe.MatchString(pathname)) {
		mt := normalizeMediaType(r.Header.Get("Content-Type"))
		if v1LibraryPersonPhotoRe.MatchString(pathname) {
			if _, ok := allowedProxyPhotoTypes[mt]; mt == "" || (mt != "application/octet-stream" && !ok) {
				writeHTTPError(w, &auth.HTTPError{
					Status:  http.StatusUnsupportedMediaType,
					Message: "Photo uploads must use a supported image Content-Type.",
					Code:    "unsupported_media_type",
				}, true)
				return
			}
		} else if (hasRequestBody(r) || mt != "") && mt != "application/json" {
			writeHTTPError(w, &auth.HTTPError{
				Status:  http.StatusUnsupportedMediaType,
				Message: "API requests must use Content-Type: application/json.",
				Code:    "unsupported_media_type",
			}, true)
			return
		}
	}

	if pathname == "/v1" || pathname == "/v1/" {
		if method != http.MethodGet {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, true)
			return
		}
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
			return
		}
		allowedPaths := make([]string, 0, len(s.cfg.PreflightAllowed))
		allowedPaths = append(allowedPaths, s.cfg.PreflightAllowed...)
		writeJSON(w, http.StatusOK, Index{
			Name:         "wgsextract",
			Version:      s.cfg.CLIVersion,
			Ops:          "/v1/ops",
			Jobs:         "/v1/jobs",
			OpenAPI:      "/v1/openapi.json",
			Lookups:      []string{"/v1/manifest", "/v1/variants", "/v1/report"},
			AllowedPaths: allowedPaths,
		})
		return
	}

	if method == http.MethodGet {
		var lookupName string
		switch pathname {
		case "/v1/manifest":
			lookupName = "read_manifest"
		case "/v1/variants":
			lookupName = "query_variants"
		case "/v1/report":
			lookupName = "report_section"
		}
		if lookupName != "" {
			if hasRequestBody(r) {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
				return
			}
			if qe, ok := s.cfg.PreflightEvaluator.(jobs.QueryLookupEvaluator); ok {
				owner := s.acquireRequestWorkspace(w, true)
				if owner == nil {
					return
				}
				defer owner.Release()
				ws := owner.mustSnapshot()
				pctx := s.buildPreflightContextForWorkspace(ws, true)
				res, err := qe.RunLookupQuery(r.Context(), lookupName, r.URL.Query(), pctx)
				if err != nil {
					writeJobsError(w, err, true)
					return
				}
				writeJSON(w, http.StatusOK, res)
				return
			}
		}
	}

	s.handleV1Proxy(w, r, requestAuthInfo{
		desktopAuthenticated: true,
		listenPort:           listenPort,
	})
}

func (s *Server) scopedHostnames(r *http.Request, listenPort int, remoteListenerReq, remoteEnabled bool) []string {
	if s.remoteListener == nil {
		return s.cfg.ExtraHostnames
	}
	if remoteListenerReq {
		return concatHostnames(s.remoteListener.AllowedHostnames(), s.cfg.ExtraHostnames)
	}
	if s.cfg.WildcardHost && remoteEnabled && !auth.IsLocalDesktopRequest(r, listenPort) {
		return concatHostnames(s.cfg.ExtraHostnames, s.remoteListener.AllowedHostnames())
	}
	return s.cfg.ExtraHostnames
}

func (s *Server) hostAllowed(r *http.Request, listenPort int, remoteListenerReq, remoteEnabled bool) bool {
	hostnames := s.scopedHostnames(r, listenPort, remoteListenerReq, remoteEnabled)
	allowed := auth.AllowedHosts(r, listenPort, hostnames)
	_, ok := allowed[strings.ToLower(r.Host)]
	return ok
}

func concatHostnames(a, b []string) []string {
	out := make([]string, 0, len(a)+len(b))
	out = append(out, a...)
	out = append(out, b...)
	return out
}

func cloneURL(u *url.URL) *url.URL {
	if u == nil {
		return nil
	}
	cp := *u
	return &cp
}

func writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store, max-age=0")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

func writeNotFound(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusNotFound)
	_, _ = w.Write([]byte("Not found"))
}

func writeHTTPError(w http.ResponseWriter, err error, jobServerReq bool) {
	var httpErr *auth.HTTPError
	status := http.StatusInternalServerError
	code := ""
	msg := "Internal server error."
	if errors.As(err, &httpErr) && httpErr != nil {
		status = httpErr.Status
		code = httpErr.Code
		msg = httpErr.Message
	} else if err != nil {
		msg = err.Error()
	}

	if jobServerReq {
		if code == "" {
			code = "bridge_request_failed"
		}
		writeJSON(w, status, Error{Error: ErrorDetail{Code: code, Message: msg}})
		return
	}
	payload := map[string]any{"error": msg}
	if code != "" {
		payload["code"] = code
	}
	writeJSON(w, status, payload)
}
