package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const (
	maxRememberedBundlePicks = 16
	bundleStateFileName      = "state.json"
	maxBundleStateBytes      = 8 << 20 // 8 MiB
)

var localeFilePattern = regexp.MustCompile(`^strings\.([A-Za-z0-9_-]+)\.toml$`)

type localeOption struct {
	Code           string `json:"code"`
	DisplayName    string `json:"displayName"`
	IsAITranslated bool   `json:"isAITranslated"`
}

type bundleSnapshot struct {
	bundleRoot     string
	manifest       *runner.BundleManifest
	generation     int64
	setupRevision  int64
	moveRevision   string
	dynamicActions map[string][]runner.ActionSpec
}

type bundleStateStatus int

const (
	bundleStateOK bundleStateStatus = iota
	bundleStateMissing
	bundleStateMalformed
)

func (s *Server) activeBundleRoot() string {
	s.bundleMu.RLock()
	root := s.bundleRoot
	s.bundleMu.RUnlock()
	if root != "" {
		return root
	}
	return s.cfg.BundleRoot
}

// snapshotBundleForRequest captures a coherent (bundleRoot, manifest, generation, dynamicActions)
// tuple under a single lock acquisition and optionally validates X-WGSE-Bundle-Generation against
// that exact snapshot.
func (s *Server) snapshotBundleForRequest(ctx context.Context, r *http.Request) (bundleSnapshot, *auth.HTTPError) {
	if ctx == nil {
		ctx = context.Background()
	}

	var requestedGen *int64
	if r != nil {
		if raw := strings.TrimSpace(r.Header.Get("X-WGSE-Bundle-Generation")); raw != "" {
			parsed, err := strconv.ParseInt(raw, 10, 64)
			if err != nil {
				return bundleSnapshot{}, &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}
			}
			requestedGen = &parsed
		}
	}

	s.bundleMu.RLock()
	if s.setupContextChanging {
		s.bundleMu.RUnlock()
		if requestedGen != nil {
			return bundleSnapshot{}, &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}
		}
		return bundleSnapshot{}, &auth.HTTPError{Status: http.StatusConflict, Message: "setupBundleChanged", Code: "setupBundleChanged"}
	}
	if s.manifest != nil {
		snap := bundleSnapshot{
			bundleRoot:     s.bundleRoot,
			manifest:       s.manifest,
			generation:     s.bundleGeneration,
			setupRevision:  s.setupRevision,
			moveRevision:   s.workspaceMoveRevision,
			dynamicActions: copyDynamicActions(s.dynamicActions),
		}
		s.bundleMu.RUnlock()
		if requestedGen != nil && *requestedGen != snap.generation {
			return bundleSnapshot{}, &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}
		}
		return snap, nil
	}
	root := s.bundleRoot
	if root == "" {
		root = s.cfg.BundleRoot
	}
	s.bundleMu.RUnlock()

	if root == "" {
		return bundleSnapshot{}, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Bundle manifest is not available.", Code: "bundle_unavailable"}
	}

	loaded, err := runner.LoadManifestFromRootWithOptions(ctx, root, s.cfg.IsOnlineOnlyPath)
	if err != nil {
		if errors.Is(err, confined.ErrOnlineOnly) {
			return bundleSnapshot{}, &auth.HTTPError{Status: http.StatusConflict, Message: "Bundle manifest is online-only and has not been downloaded locally.", Code: "online_only"}
		}
		return bundleSnapshot{}, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Bundle manifest is not available.", Code: "bundle_unavailable"}
	}

	s.bundleMu.Lock()
	if s.setupContextChanging {
		s.bundleMu.Unlock()
		if requestedGen != nil {
			return bundleSnapshot{}, &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}
		}
		return bundleSnapshot{}, &auth.HTTPError{Status: http.StatusConflict, Message: "setupBundleChanged", Code: "setupBundleChanged"}
	}
	if s.manifest == nil && (s.bundleRoot == "" || s.bundleRoot == root) {
		s.bundleRoot = root
		s.manifest = loaded
	}
	snap := bundleSnapshot{
		bundleRoot:     s.bundleRoot,
		manifest:       s.manifest,
		generation:     s.bundleGeneration,
		setupRevision:  s.setupRevision,
		moveRevision:   s.workspaceMoveRevision,
		dynamicActions: copyDynamicActions(s.dynamicActions),
	}
	s.bundleMu.Unlock()

	if snap.manifest == nil {
		return bundleSnapshot{}, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Bundle manifest is not available.", Code: "bundle_unavailable"}
	}
	if requestedGen != nil && *requestedGen != snap.generation {
		return bundleSnapshot{}, &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}
	}
	return snap, nil
}

// admitBundleRun atomically verifies that expectedGen is still current and no bundle switch
// is in progress, registering the run BEFORE releasing s.bundleMu so a concurrent bundle load
// cannot complete TerminateAll before this run starts.
func (s *Server) admitBundleRun(expectedGen int64, runID string, active *activeActionRun, cancel context.CancelFunc) (release func(), herr *auth.HTTPError) {
	s.bundleMu.Lock()
	if s.serverCtx.Err() != nil {
		s.bundleMu.Unlock()
		return nil, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "The server is shutting down.", Code: "server_stopped"}
	}
	if s.setupContextChanging || s.bundleGeneration != expectedGen {
		s.bundleMu.Unlock()
		return nil, &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}
	}
	if runID != "" {
		s.activeRunsMu.Lock()
		if _, dup := s.activeRuns[runID]; dup {
			s.activeRunsMu.Unlock()
			s.bundleMu.Unlock()
			return nil, &auth.HTTPError{Status: http.StatusConflict, Message: "Run ID is already in use.", Code: "conflict"}
		}
		s.activeRuns[runID] = active
		s.activeRunsMu.Unlock()
	}
	s.nextAdmittedRunID++
	admitID := s.nextAdmittedRunID
	entry := &admittedBundleRun{
		gen:    expectedGen,
		cancel: cancel,
		done:   make(chan struct{}),
	}
	s.admittedRuns[admitID] = entry
	s.bundleMu.Unlock()

	var once bool
	return func() {
		s.bundleMu.Lock()
		if !once {
			once = true
			delete(s.admittedRuns, admitID)
			close(entry.done)
		}
		s.bundleMu.Unlock()
		if runID != "" {
			s.activeRunsMu.Lock()
			delete(s.activeRuns, runID)
			s.activeRunsMu.Unlock()
		}
	}, nil
}

// RememberPickedBundle authorizes path for a subsequent POST /api/bundle/load (bounded FIFO of 16).
func (s *Server) RememberPickedBundle(pickedPath string) {
	if pickedPath == "" {
		return
	}
	s.pickedBundlesMu.Lock()
	defer s.pickedBundlesMu.Unlock()
	if s.pickedBundles == nil {
		s.pickedBundles = make(map[string]struct{})
	}
	if _, exists := s.pickedBundles[pickedPath]; !exists {
		s.pickedOrder = append(s.pickedOrder, pickedPath)
		s.pickedBundles[pickedPath] = struct{}{}
		for len(s.pickedOrder) > maxRememberedBundlePicks {
			evict := s.pickedOrder[0]
			s.pickedOrder = s.pickedOrder[1:]
			delete(s.pickedBundles, evict)
		}
	}
}

func (s *Server) consumePickedBundle(requested string) bool {
	s.pickedBundlesMu.Lock()
	defer s.pickedBundlesMu.Unlock()
	if _, ok := s.pickedBundles[requested]; !ok {
		return false
	}
	delete(s.pickedBundles, requested)
	for i, p := range s.pickedOrder {
		if p == requested {
			s.pickedOrder = append(s.pickedOrder[:i], s.pickedOrder[i+1:]...)
			break
		}
	}
	return true
}

func isBundleFileOrDir(p string) bool {
	lower := strings.ToLower(filepath.Base(p))
	if lower == "manifest.json" {
		return true
	}
	info, err := os.Stat(p)
	return err == nil && info.IsDir()
}

// handleLocales serves GET /api/locales. This route is explicitly remote-allowed (matching
// auth.IsRemoteSessionAllowedRoute) while respecting remote-access rollback suppression.
func (s *Server) handleLocales(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if info.remoteSession != nil && s.isRemoteAccessSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
		return
	}
	var manifest *runner.BundleManifest
	bundleRoot := s.activeBundleRoot()
	if snap, herr := s.snapshotBundleForRequest(r.Context(), nil); herr == nil {
		manifest = snap.manifest
		bundleRoot = snap.bundleRoot
	}
	defaultCode, options := s.collectLocaleOptions(r.Context(), manifest, bundleRoot)

	if info.remoteSession != nil && s.isRemoteAccessSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"defaultLocalizationCode": defaultCode,
		"options":                 options,
	})
}

func (s *Server) handleManifest(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), nil)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	bundleState, stateErr := s.loadBundleStateWithRecovery(r.Context(), snap.bundleRoot)
	if stateErr != nil {
		writeHTTPError(w, stateErr, false)
		return
	}
	s.forgetStaleSetupRun(r.Context(), snap.manifest, snap.bundleRoot, bundleState)
	cliRuntimeReady := s.cliRuntimeReadyForManifest(r.Context(), snap.manifest, snap.bundleRoot)
	stateWarning := s.takeBundleStateWarning(snap.bundleRoot)

	defaultCode, rawOptions := s.collectLocaleOptions(r.Context(), snap.manifest, snap.bundleRoot)

	requestedLocale := strings.TrimSpace(r.URL.Query().Get("locale"))
	if requestedLocale == "" && !r.URL.Query().Has("locale") {
		requestedLocale = s.cfg.DefaultLocale
	}
	hasOption := func(code string) bool {
		for _, o := range rawOptions {
			if o.Code == code {
				return true
			}
		}
		return false
	}
	savedLocale, _ := bundleState["localizationCode"].(string)
	effectiveLocale := ""
	switch {
	case requestedLocale != "" && hasOption(requestedLocale):
		effectiveLocale = requestedLocale
	case savedLocale != "" && hasOption(savedLocale):
		effectiveLocale = savedLocale
	default:
		if matched := matchLocalizationCode(preferredLocalesFromHeader(r.Header.Get("Accept-Language")), rawOptions); matched != "" {
			effectiveLocale = matched
		} else if defaultCode != "" {
			effectiveLocale = defaultCode
		} else {
			effectiveLocale = "en"
		}
	}

	table := s.loadStringTable(r.Context(), snap.manifest, effectiveLocale, snap.bundleRoot)
	localizedOptions := make([]localeOption, len(rawOptions))
	for i, opt := range rawOptions {
		cp := opt
		if translated, ok := table["language.names."+opt.Code]; ok && strings.TrimSpace(translated) != "" {
			cp.DisplayName = translated
		}
		localizedOptions[i] = cp
	}
	localizedManifest := localizeManifestRaw(snap.manifest.Raw, table)
	labels := localizationLabels(table)
	iconMap := s.loadIconMap(r.Context(), snap.bundleRoot)

	configFilePaths, configValues, fieldValues, checkedOptions, configWarnings := s.initialManifestBootstrapValues(snap.manifest, snap.bundleRoot, bundleState)

	// Localize saved jobHistory titles and normalize legacy status/timestamp entries.
	if rawHist, ok := bundleState["jobHistory"].([]any); ok && len(rawHist) > 0 {
		localizedHist := make([]any, len(rawHist))
		for i, item := range rawHist {
			if jm, ok := item.(map[string]any); ok && jm != nil {
				cp := deepCloneMap(jm)
				normalizeClassicJobHistoryEntry(cp, table)
				localizedHist[i] = cp
			} else {
				localizedHist[i] = item
			}
		}
		bundleState["jobHistory"] = localizedHist
	}

	netSettings := s.readNetworkSettingsPayload()
	wsDir := s.activeWorkspaceDir()
	defaultWS := ""
	if snap.manifest.DefaultUsersWorkspace != "" {
		defaultWS = runner.ExpandPathTokens(snap.manifest.DefaultUsersWorkspace, snap.bundleRoot, wsDir, s.cfg.AppSupportDir, "")
	}
	isDefaultWS := defaultWS == "" || filepath.Clean(wsDir) == filepath.Clean(defaultWS)

	lastDocs := map[string]any{}
	if lrd := s.readLastResultDocPaths(snap.bundleRoot); lrd != nil {
		if lrd.Last != "" {
			lastDocs["last"] = lrd.Last
		}
		if lrd.LastFailed != "" {
			lastDocs["lastFailed"] = lrd.LastFailed
		}
	}

	// Verify bundle did not change while assembling the bootstrap response.
	s.bundleMu.RLock()
	stillCurrent := !s.setupContextChanging && s.bundleRoot == snap.bundleRoot && s.bundleGeneration == snap.generation && s.setupRevision == snap.setupRevision
	s.bundleMu.RUnlock()
	if !stillCurrent {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "setupBundleChanged", Code: "setupBundleChanged"}, false)
		return
	}

	payload := map[string]any{
		"bundleRoot":               snap.bundleRoot,
		"bundleRootPath":           snap.bundleRoot,
		"sourceRootPath":           snap.bundleRoot,
		"usersWorkspacePath":       wsDir,
		"cloudStorageAliases":      nil,
		"localizationCode":         effectiveLocale,
		"defaultLocalizationCode":  defaultCode,
		"localizationOptions":      localizedOptions,
		"usingSystemDefaultLocale": requestedLocale == "" && savedLocale == "",
		"labels":                   labels,
		"iconMap":                  iconMap,
		"manifest":                 localizedManifest,
		"bundleState":              bundleState,
		"configWarnings":           configWarnings,
		"configFilePaths":          configFilePaths,
		"configValues":             configValues,
		"fieldValues":              fieldValues,
		"checkedOptions":           checkedOptions,
		"lastResultDocumentPaths":  lastDocs,
		"networkSettings":          netSettings,
		"workspaceLocation": map[string]any{
			"workspaceRoot": wsDir,
			"defaultRoot":   defaultWS,
			"usingDefault":  isDefaultWS,
		},
		"workspaceMoveRevision": snap.moveRevision,
		"setupRevision":         snap.setupRevision,
		"bundleGeneration":      snap.generation,
		"cliRuntimeReady":       cliRuntimeReady,
	}
	if err := s.cliRuntimeErrorForManifest(r.Context(), snap.manifest); err != nil {
		payload["cliRuntimeError"] = err.Error()
		payload["cliRuntimeErrorCode"] = jobsErrToHTTPError(err).Code
	}
	if stateWarning != "" {
		payload["stateWarning"] = stateWarning
	}
	appVersion := s.cfg.AppVersion
	if appVersion == "" && s.cfg.AppVersionDev && snap.manifest != nil && snap.manifest.Version != "" {
		appVersion = snap.manifest.Version
	}
	if appVersion != "" {
		payload["appVersion"] = appVersion
		if s.cfg.AppVersionDev {
			payload["appVersionDev"] = true
		}
	}
	if autoRunSetupEnabled() {
		payload["autoRunSetup"] = true
	}
	if s.nextRoot != nil {
		appSettings := s.readAppSettingsMap()
		uiVal := "classic"
		if savedUI, _ := appSettings["ui"].(string); savedUI == "next" || savedUI == "classic" {
			uiVal = savedUI
		} else if s.preferNextUI() {
			uiVal = "next"
		}
		payload["uiPreference"] = uiVal
	}
	writeJSON(w, http.StatusOK, payload)
}

// NetworkSettings mirrors gui/app/shared/network-settings.ts.
type networkSettingsState struct {
	Consent           string
	AllowUpdateChecks bool
	Mode              string
	DetectedCost      string
	EffectiveMode     string
}

func networkSettingsFromMap(m map[string]any, detectedCost string) networkSettingsState {
	mode, _ := m["networkMode"].(string)
	if mode != "off" && mode != "low" && mode != "full" && mode != "automatic" {
		mode = "automatic"
	}
	consent, _ := m["networkConsent"].(string)
	if consent != "accepted" && consent != "deferred" {
		consent = "pending"
	}
	allowUpdates := m["privacyMode"] != true && m["checkForUpdatesAtLaunch"] != false
	if detectedCost != "unconstrained" && detectedCost != "constrained" && detectedCost != "unknown" {
		detectedCost = "unknown"
	}
	effective := computeEffectiveNetworkMode(consent, mode, detectedCost)
	return networkSettingsState{
		Consent:           consent,
		AllowUpdateChecks: allowUpdates,
		Mode:              mode,
		DetectedCost:      detectedCost,
		EffectiveMode:     effective,
	}
}

func computeEffectiveNetworkMode(consent, mode, detectedCost string) string {
	if consent == "pending" {
		return "off"
	}
	if mode != "automatic" {
		return mode
	}
	// Classic parity (gui/app/shared/network-settings.ts): unknown or constrained cost maps to "low", NEVER "full".
	if detectedCost == "unconstrained" {
		return "full"
	}
	return "low"
}

func (s *Server) detectNetworkCost() string {
	if s.cfg.DetectNetworkCost != nil {
		switch s.cfg.DetectNetworkCost() {
		case "unconstrained":
			return "unconstrained"
		case "constrained":
			return "constrained"
		default:
			return "unknown"
		}
	}
	if s.cfg.EffectiveNetworkMode != nil {
		switch s.cfg.EffectiveNetworkMode() {
		case "full":
			return "unconstrained"
		case "low":
			return "constrained"
		default:
			return "unknown"
		}
	}
	return "unknown"
}

func (s *Server) readNetworkSettingsState() networkSettingsState {
	m := s.readAppSettingsMap()
	return networkSettingsFromMap(m, s.detectNetworkCost())
}

func (s *Server) policyNetworkSettings() policy.NetworkSettings {
	st := s.readNetworkSettingsState()
	return policy.NetworkSettings{
		Consent:           policy.DesktopConsentState(st.Consent),
		AllowUpdateChecks: st.AllowUpdateChecks,
		Mode:              policy.NetworkPreference(st.Mode),
		DetectedCost:      policy.NetworkCost(st.DetectedCost),
	}
}

func (s *Server) readNetworkSettingsPayload() map[string]any {
	st := s.readNetworkSettingsState()
	return map[string]any{
		"consent":           st.Consent,
		"allowUpdateChecks": st.AllowUpdateChecks,
		"mode":              st.Mode,
		"detectedCost":      st.DetectedCost,
		"effectiveMode":     st.EffectiveMode,
	}
}

func (s *Server) effectiveNetworkMode() string {
	return s.readNetworkSettingsState().EffectiveMode
}

func (s *Server) acceptNetworkConsentForSetup() {
	_ = s.updateAppSettingsMap(func(m map[string]any) {
		cur := networkSettingsFromMap(m, "unknown")
		if cur.Consent == "deferred" {
			delete(m, "privacyMode")
			m["checkForUpdatesAtLaunch"] = cur.AllowUpdateChecks
			m["networkConsent"] = "accepted"
		}
	})
}

func (s *Server) handleNetworkSettingsGet(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	writeJSON(w, http.StatusOK, s.readNetworkSettingsPayload())
}

// handleNetworkSettingsSave preserves Classic's locked first-choice consent transition and wire schema.
func (s *Server) handleNetworkSettingsSave(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var raw map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &raw); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	var (
		hasConsent bool
		consentVal string
		hasMode    bool
		modeVal    string
		hasAllow   bool
		allowVal   bool
	)
	if v, exists := raw["consent"]; exists && v != nil {
		sv, ok := v.(string)
		if !ok || (sv != "accepted" && sv != "deferred") {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid network settings.", Code: "usage"}, false)
			return
		}
		hasConsent = true
		consentVal = sv
	}
	if v, exists := raw["mode"]; exists && v != nil {
		sv, ok := v.(string)
		if !ok || (sv != "automatic" && sv != "full" && sv != "low" && sv != "off") {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid network settings.", Code: "usage"}, false)
			return
		}
		hasMode = true
		modeVal = sv
	}
	if v, exists := raw["allowUpdateChecks"]; exists && v != nil {
		bv, ok := v.(bool)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid network settings.", Code: "usage"}, false)
			return
		}
		hasAllow = true
		allowVal = bv
	}

	var (
		recordedChoice bool
		conflictErr    *auth.HTTPError
		savedSnap      map[string]any
	)
	if err := s.updateAppSettingsMap(func(m map[string]any) {
		cur := networkSettingsFromMap(m, "unknown")
		if cur.Consent == "pending" {
			if !hasConsent {
				conflictErr = &auth.HTTPError{Status: http.StatusConflict, Message: "Choose your network preferences first.", Code: "consent_required"}
				return
			}
			recordedChoice = true
			delete(m, "privacyMode")
			// Classic contract: "accepted" (OK) enables update checks; "deferred" (Not now) turns them off.
			m["checkForUpdatesAtLaunch"] = (consentVal == "accepted")
			m["networkConsent"] = consentVal
			if hasMode {
				m["networkMode"] = modeVal
			}
		} else if !hasConsent {
			// Consent is already recorded: allow mode & allowUpdateChecks updates,
			// but a stale consent dialog (sending consent != nil) MUST NOT overwrite the recorded choice.
			delete(m, "privacyMode")
			nextAllow := cur.AllowUpdateChecks
			if hasAllow {
				nextAllow = allowVal
			}
			m["checkForUpdatesAtLaunch"] = nextAllow
			if hasMode {
				m["networkMode"] = modeVal
			}
		}
		savedSnap = make(map[string]any, len(m))
		for k, v := range m {
			savedSnap[k] = v
		}
	}); err != nil {
		writeHTTPError(w, err, false)
		return
	}
	if conflictErr != nil {
		writeHTTPError(w, conflictErr, false)
		return
	}
	st := networkSettingsFromMap(savedSnap, s.detectNetworkCost())
	writeJSON(w, http.StatusOK, map[string]any{
		"consent":           st.Consent,
		"allowUpdateChecks": st.AllowUpdateChecks,
		"mode":              st.Mode,
		"detectedCost":      st.DetectedCost,
		"effectiveMode":     st.EffectiveMode,
		"recordedChoice":    recordedChoice,
	})
}

func (s *Server) handleBundleLoad(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		Path string `json:"path"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	requested := strings.TrimSpace(body.Path)
	if requested == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a non-empty bundle path.", Code: "usage"}, false)
		return
	}
	if !s.consumePickedBundle(requested) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Bundles can only be loaded from a path chosen in the file dialog.", Code: "forbidden"}, false)
		return
	}

	// Serialize all bundle transitions so concurrent loads cannot race or clobber setupContextChanging.
	s.bundleTransitionMu.Lock()
	defer s.bundleTransitionMu.Unlock()

	var (
		newRoot  string
		manifest *runner.BundleManifest
		err      error
	)
	if s.cfg.BundleLoaderFunc != nil {
		newRoot, manifest, err = s.cfg.BundleLoaderFunc(r.Context(), requested)
	} else {
		newRoot, manifest, err = s.loadBundleFromPath(r.Context(), requested)
	}
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: err.Error(), Code: "bundle_load_failed"}, false)
		return
	}

	// Atomically stop admitting new runs for the old generation and snapshot all currently admitted runs.
	s.bundleMu.Lock()
	s.setupContextChanging = true
	runsToDrain := make([]*admittedBundleRun, 0, len(s.admittedRuns))
	for _, run := range s.admittedRuns {
		runsToDrain = append(runsToDrain, run)
	}
	s.bundleMu.Unlock()

	defer func() {
		s.bundleMu.Lock()
		s.setupContextChanging = false
		s.bundleMu.Unlock()
	}()

	// Revoke all admitted runs from the old generation.
	for _, run := range runsToDrain {
		if run.cancel != nil {
			run.cancel()
		}
	}

	stopCtx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()

	// Stop the old managed job server and clear the proxy workspace snapshot immediately so
	// no request can send the old bearer token to a dead or reused loopback port.
	oldJobMgr := s.currentJobManager()
	if oldJobMgr != nil {
		if err := oldJobMgr.Stop(stopCtx, nil); err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Could not stop active job server before switching bundles: " + err.Error(), Code: "bundle_switch_failed"}, false)
			return
		}
	}
	_, _ = s.updateWorkspaceManaged(nil, "", false, true)

	if s.pm != nil {
		if err := s.pm.TerminateAll(stopCtx); err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Could not terminate active bundle processes before switching bundles: " + err.Error(), Code: "bundle_switch_failed"}, false)
			return
		}
	}

	// Drain all admitted runs before committing the new generation.
	for _, run := range runsToDrain {
		select {
		case <-run.done:
		case <-stopCtx.Done():
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Timed out draining active commands before switching bundles.", Code: "bundle_switch_failed"}, false)
			return
		}
	}

	// Wait for already-admitted state.json writes to finish committing on disk without
	// abandoning a WaitGroup goroutine if the request context is cancelled or times out.
	s.bundleMu.Lock()
	var stateIdle <-chan struct{}
	if s.admittedStateWrites > 0 {
		if s.admittedStateWritesIdle == nil {
			s.admittedStateWritesIdle = make(chan struct{})
		}
		stateIdle = s.admittedStateWritesIdle
	}
	beforeWaitHook := s.onBeforeStateWriteWait
	afterWaitHook := s.onAfterStateWriteWait
	s.bundleMu.Unlock()

	if beforeWaitHook != nil {
		beforeWaitHook()
	}
	if stateIdle != nil {
		select {
		case <-stateIdle:
		case <-stopCtx.Done():
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Timed out waiting for saved state writes before switching bundles.", Code: "bundle_switch_failed"}, false)
			return
		}
	}
	if err := stopCtx.Err(); err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Timed out waiting for saved state writes before switching bundles.", Code: "bundle_switch_failed"}, false)
		return
	}
	if afterWaitHook != nil {
		afterWaitHook()
	}

	// Replace the managed job server spec with the new bundle's jobServer spec (if managed).
	if oldJobMgr != nil || s.cfg.ManageJobServer {
		newMgr := s.newManagedJobServerForBundle(newRoot, manifest)
		s.setJobManager(newMgr)
	}

	s.bundleMu.Lock()
	s.bundleRoot = newRoot
	s.manifest = manifest
	s.dynamicActions = make(map[string][]runner.ActionSpec)
	s.setupRevision++
	s.bundleGeneration++
	gen := s.bundleGeneration
	setupRev := s.setupRevision
	s.bundleMu.Unlock()

	writeJSON(w, http.StatusOK, map[string]any{
		"bundleRoot":       newRoot,
		"bundleRootPath":   newRoot,
		"manifest":         manifest.Raw,
		"bundleGeneration": gen,
		"setupRevision":    setupRev,
	})
}

func (s *Server) loadBundleFromPath(ctx context.Context, requested string) (string, *runner.BundleManifest, error) {
	resolved, err := filepath.Abs(requested)
	if err != nil {
		return "", nil, err
	}
	info, err := os.Stat(resolved)
	if err != nil {
		return "", nil, errors.New("Choose a bundle folder or manifest.json file.")
	}
	root := resolved
	if !info.IsDir() {
		if strings.ToLower(filepath.Base(resolved)) != "manifest.json" {
			return "", nil, errors.New("Choose a bundle folder or manifest.json file.")
		}
		root = filepath.Dir(resolved)
	}
	manifest, err := runner.LoadManifestFromRootWithOptions(ctx, root, s.cfg.IsOnlineOnlyPath)
	if err != nil {
		return "", nil, err
	}
	return root, manifest, nil
}

func (s *Server) handleStateSave(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		BundleGeneration *int64         `json:"bundleGeneration"`
		State            map[string]any `json:"state"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.BundleGeneration == nil || *body.BundleGeneration < 0 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected non-negative bundleGeneration.", Code: "usage"}, false)
		return
	}
	if body.State == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected state object.", Code: "usage"}, false)
		return
	}

	s.bundleMu.RLock()
	curGen := s.bundleGeneration
	changing := s.setupContextChanging
	bundleRoot := s.bundleRoot
	s.bundleMu.RUnlock()
	if bundleRoot == "" {
		bundleRoot = s.cfg.BundleRoot
	}
	if changing || *body.BundleGeneration != curGen {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}, false)
		return
	}
	if bundleRoot == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Bundle root is not configured.", Code: "bundle_unavailable"}, false)
		return
	}

	updated, err := s.saveBundleStatePatch(bundleRoot, body.State, func() error {
		s.bundleMu.RLock()
		defer s.bundleMu.RUnlock()
		if s.setupContextChanging || s.bundleGeneration != *body.BundleGeneration || (s.bundleRoot != "" && s.bundleRoot != bundleRoot) {
			return &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}
		}
		return nil
	})
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}
	writeJSON(w, http.StatusOK, updated)
}

func defaultBundleState() map[string]any {
	return map[string]any{
		"localizationCode":          nil,
		"configFilePaths":           map[string]any{},
		"fieldValues":               map[string]any{},
		"autoFilledFieldIDs":        []any{},
		"checkedOptions":            map[string]any{},
		"selectedPageID":            nil,
		"sectionExpansion":          map[string]any{},
		"setupRun":                  nil,
		"jobHistory":                []any{},
		"dismissedJobIDs":           []any{},
		"iconSet":                   "platform",
		"colorTheme":                "system",
		"useNamesInLinks":           true,
		"healthTasksAcknowledged":   false,
		"healthTasksConsentVersion": 0,
		"webUIFont":                 "system",
		"uiMode":                    "basic",
	}
}

func parseHealthGateConsentVersion(raw any) int {
	if v, ok := jsonInt64Value(raw); ok && v > 0 {
		return int(v)
	}
	return 0
}

func normalizeBundleStateHealthGate(state map[string]any) {
	ver := parseHealthGateConsentVersion(state["healthTasksConsentVersion"])
	if ver == 0 {
		if ack, ok := state["healthTasksAcknowledged"].(bool); ok && ack {
			ver = 1
		}
	}
	state["healthTasksConsentVersion"] = ver
	state["healthTasksAcknowledged"] = policy.Default().HealthGateAcknowledged(ver)
}

func (s *Server) recordBundleStateWarning(bundleRoot, warning string) {
	canonical, err := confined.CanonicalRoot(bundleRoot)
	if err != nil {
		canonical = bundleRoot
	}
	s.bundleMu.Lock()
	if s.bundleStateWarnings == nil {
		s.bundleStateWarnings = make(map[string]string)
	}
	s.bundleStateWarnings[canonical] = warning
	s.bundleMu.Unlock()
}

func (s *Server) takeBundleStateWarning(bundleRoot string) string {
	canonical, err := confined.CanonicalRoot(bundleRoot)
	if err != nil {
		canonical = bundleRoot
	}
	s.bundleMu.Lock()
	defer s.bundleMu.Unlock()
	w := s.bundleStateWarnings[canonical]
	delete(s.bundleStateWarnings, canonical)
	return w
}

// readBundleStateConfined reads bundleRoot/state.json strictly confined inside bundleRoot
// without following symlinks, checking online-only metadata BEFORE opening content, and
// distinguishing missing vs malformed JSON vs symlink/IO/online-only errors.
func (s *Server) readBundleStateConfined(ctx context.Context, bundleRoot string) (map[string]any, bundleStateStatus, error) {
	base := defaultBundleState()
	if bundleRoot == "" {
		return base, bundleStateMissing, nil
	}
	raw, err := confined.ReadRegularInRootNoFollow(ctx, bundleRoot, bundleStateFileName, maxBundleStateBytes, s.cfg.IsOnlineOnlyPath)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return base, bundleStateMissing, nil
		}
		return nil, bundleStateMalformed, err
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	var parsed any
	if err := dec.Decode(&parsed); err != nil {
		return base, bundleStateMalformed, nil
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		return base, bundleStateMalformed, nil
	}
	obj, ok := parsed.(map[string]any)
	if !ok || obj == nil {
		return base, bundleStateMalformed, nil
	}
	for k, v := range obj {
		base[k] = v
	}
	normalizeBundleStateHealthGate(base)
	return base, bundleStateOK, nil
}

func preserveCorruptBundleState(canonicalRoot string) (string, error) {
	meta, err := confined.StatInDirNoFollow(canonicalRoot, bundleStateFileName)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return "", nil
		}
		return "", err
	}
	if meta.IsSymlink {
		return "", confined.ErrSymlink
	}
	if !meta.IsRegular {
		return "", confined.ErrNotRegular
	}
	ts := strings.ReplaceAll(time.Now().UTC().Format(time.RFC3339Nano), ":", "-")
	src := filepath.Join(canonicalRoot, bundleStateFileName)
	backup := fmt.Sprintf("%s.corrupt-%s", src, ts)
	if err := os.Rename(src, backup); err != nil {
		return "", err
	}
	return backup, nil
}

// loadBundleStateWithRecovery loads state.json safely; if malformed JSON is encountered on a
// regular confined file, moves the original aside to state.json.corrupt-<ts> and queues a warning.
// Symlinks, non-regular files, online-only placeholders, and IO errors are rejected without touching disk.
func (s *Server) loadBundleStateWithRecovery(ctx context.Context, bundleRoot string) (map[string]any, error) {
	if bundleRoot == "" {
		return defaultBundleState(), nil
	}
	canonicalRoot, err := confined.CanonicalRoot(bundleRoot)
	if err != nil {
		return nil, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Invalid bundle directory.", Code: "state_read_failed"}
	}
	state, status, err := s.readBundleStateConfined(ctx, canonicalRoot)
	if err != nil {
		return nil, mapBundleStateError(err)
	}
	if status != bundleStateMalformed {
		return state, nil
	}
	// Preserve the malformed file under the confined state lock before resetting to defaults.
	statePath := filepath.Join(canonicalRoot, bundleStateFileName)
	var recovered map[string]any
	lockErr := auth.WithSettingsFileLock(statePath, func(target string) error {
		if filepath.Clean(target) != filepath.Clean(statePath) {
			return &auth.HTTPError{Status: http.StatusForbidden, Message: "Bundle state path cannot be a symlink.", Code: "forbidden"}
		}
		recheck, restatus, rerr := s.readBundleStateConfined(ctx, canonicalRoot)
		if rerr != nil {
			return mapBundleStateError(rerr)
		}
		if restatus != bundleStateMalformed {
			recovered = recheck
			return nil
		}
		backupPath, perr := preserveCorruptBundleState(canonicalRoot)
		if perr != nil {
			return mapBundleStateError(perr)
		}
		if backupPath != "" {
			s.recordBundleStateWarning(canonicalRoot, fmt.Sprintf("Saved app state could not be read; it was reset and the old file was kept at %s.", backupPath))
		}
		recovered = defaultBundleState()
		return nil
	})
	if lockErr != nil {
		return nil, lockErr
	}
	return recovered, nil
}

func mapBundleStateError(err error) *auth.HTTPError {
	var httpErr *auth.HTTPError
	if errors.As(err, &httpErr) && httpErr != nil {
		return httpErr
	}
	switch {
	case errors.Is(err, confined.ErrSymlink), errors.Is(err, confined.ErrOutsideRoot):
		return &auth.HTTPError{Status: http.StatusForbidden, Message: "Bundle state file cannot be a symlink.", Code: "forbidden"}
	case errors.Is(err, confined.ErrOnlineOnly):
		return &auth.HTTPError{Status: http.StatusConflict, Message: "Bundle state file is online-only and has not been downloaded locally.", Code: "online_only"}
	case errors.Is(err, confined.ErrNotRegular):
		return &auth.HTTPError{Status: http.StatusBadRequest, Message: "Bundle state path is not a regular file.", Code: "invalid_state"}
	default:
		return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not access bundle state file.", Code: "state_io_error"}
	}
}

func (s *Server) readBundleState(bundleRoot string) map[string]any {
	state, status, err := s.readBundleStateConfined(context.Background(), bundleRoot)
	if err != nil || status != bundleStateOK {
		return defaultBundleState()
	}
	return state
}

func applyBundleStatePatch(current, patch map[string]any) {
	for k, v := range patch {
		switch k {
		case "finishedJob":
			if jobMap, ok := v.(map[string]any); ok && jobMap != nil {
				var hist []any
				if existing, ok := current["jobHistory"].([]any); ok {
					hist = append(hist, existing...)
				}
				jobID, _ := jobMap["id"].(string)
				filtered := make([]any, 0, len(hist)+1)
				filtered = append(filtered, jobMap)
				for _, item := range hist {
					if m, ok := item.(map[string]any); ok && jobID != "" && m["id"] == jobID {
						continue
					}
					filtered = append(filtered, item)
					if len(filtered) >= maxClassicRecentActions {
						break
					}
				}
				current["jobHistory"] = filtered
			}
		case "removedJobIDs":
			if rawIDs, ok := v.([]any); ok {
				removeSet := make(map[string]struct{}, len(rawIDs))
				for _, item := range rawIDs {
					if id, ok := item.(string); ok && id != "" {
						removeSet[id] = struct{}{}
					}
				}
				if existing, ok := current["jobHistory"].([]any); ok {
					kept := make([]any, 0, len(existing))
					for _, item := range existing {
						if m, ok := item.(map[string]any); ok {
							if id, _ := m["id"].(string); id != "" {
								if _, drop := removeSet[id]; drop {
									continue
								}
							}
						}
						kept = append(kept, item)
					}
					current["jobHistory"] = kept
				}
			}
		case "dismissJobID":
			if id, ok := v.(string); ok && id != "" {
				var dismissed []any
				if existing, ok := current["dismissedJobIDs"].([]any); ok {
					dismissed = append(dismissed, existing...)
				}
				found := false
				for _, item := range dismissed {
					if item == id {
						found = true
						break
					}
				}
				if !found {
					dismissed = append(dismissed, id)
				}
				if len(dismissed) > 512 {
					dismissed = dismissed[len(dismissed)-512:]
				}
				current["dismissedJobIDs"] = dismissed
			}
		case "healthTasksAcknowledged", "healthTasksConsentVersion":
			// Handled monotonically below after the loop so a lower version or false
			// can never withdraw or downgrade a recorded consent_version.
		default:
			current[k] = v
		}
	}
	if _, hasVer := patch["healthTasksConsentVersion"]; hasVer || patch["healthTasksAcknowledged"] != nil {
		curVer := parseHealthGateConsentVersion(current["healthTasksConsentVersion"])
		if curVer == 0 {
			if ack, ok := current["healthTasksAcknowledged"].(bool); ok && ack {
				curVer = 1
			}
		}
		explicitVer := parseHealthGateConsentVersion(patch["healthTasksConsentVersion"])
		legacyVer := 0
		if ack, ok := patch["healthTasksAcknowledged"].(bool); ok && ack {
			legacyVer = policy.Default().HealthGateConsentVersion()
		}
		nextVer := curVer
		if explicitVer > nextVer {
			nextVer = explicitVer
		}
		if legacyVer > nextVer {
			nextVer = legacyVer
		}
		current["healthTasksConsentVersion"] = nextVer
		current["healthTasksAcknowledged"] = policy.Default().HealthGateAcknowledged(nextVer)
	}
}

func (s *Server) saveBundleStatePatch(bundleRoot string, patch map[string]any, verify func() error) (map[string]any, error) {
	return s.saveBundleStatePatchIf(bundleRoot, patch, verify, nil)
}

func (s *Server) saveBundleStatePatchIf(
	bundleRoot string,
	patch map[string]any,
	verify func() error,
	verifyCurrent func(current map[string]any) error,
) (map[string]any, error) {
	canonicalRoot, err := confined.CanonicalRoot(bundleRoot)
	if err != nil {
		return nil, mapBundleStateError(err)
	}
	// Pre-check that state.json is NOT a symlink or non-regular file BEFORE calling WithSettingsFileLock,
	// so locking never resolves or creates a lock file outside canonicalRoot.
	if preMeta, serr := confined.StatInDirNoFollow(canonicalRoot, bundleStateFileName); serr == nil {
		if preMeta.IsSymlink {
			return nil, mapBundleStateError(confined.ErrSymlink)
		}
		if !preMeta.IsRegular {
			return nil, mapBundleStateError(confined.ErrNotRegular)
		}
	} else if !errors.Is(serr, os.ErrNotExist) {
		return nil, mapBundleStateError(serr)
	}

	s.bundleMu.RLock()
	admitHook := s.onBeforeStateWriteAdmit
	s.bundleMu.RUnlock()
	if admitHook != nil {
		admitHook()
	}
	s.bundleMu.Lock()
	if s.setupContextChanging {
		s.bundleMu.Unlock()
		return nil, &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}
	}
	s.admittedStateWrites++
	s.bundleMu.Unlock()
	defer func() {
		s.bundleMu.Lock()
		s.admittedStateWrites--
		if s.admittedStateWrites == 0 && s.admittedStateWritesIdle != nil {
			close(s.admittedStateWritesIdle)
			s.admittedStateWritesIdle = nil
		}
		s.bundleMu.Unlock()
	}()

	statePath := filepath.Join(canonicalRoot, bundleStateFileName)
	var result map[string]any
	err = auth.WithSettingsFileLock(statePath, func(target string) error {
		if filepath.Clean(target) != filepath.Clean(statePath) {
			return mapBundleStateError(confined.ErrSymlink)
		}
		if verify != nil {
			if err := verify(); err != nil {
				return err
			}
		}
		// Re-verify no symlink was raced into place after lock acquisition.
		if meta, serr := confined.StatInDirNoFollow(canonicalRoot, bundleStateFileName); serr == nil {
			if meta.IsSymlink {
				return mapBundleStateError(confined.ErrSymlink)
			}
			if !meta.IsRegular {
				return mapBundleStateError(confined.ErrNotRegular)
			}
		} else if !errors.Is(serr, os.ErrNotExist) {
			return mapBundleStateError(serr)
		}

		current, status, rerr := s.readBundleStateConfined(context.Background(), canonicalRoot)
		if rerr != nil {
			// Refuse to overwrite on symlink, non-regular, online-only, or IO error.
			return mapBundleStateError(rerr)
		}
		if status == bundleStateMalformed {
			// Preserve corrupt original before resetting and writing the new state (Classic parity).
			backupPath, perr := preserveCorruptBundleState(canonicalRoot)
			if perr != nil {
				return mapBundleStateError(perr)
			}
			if backupPath != "" {
				s.recordBundleStateWarning(canonicalRoot, fmt.Sprintf("Saved app state could not be read; it was reset and the old file was kept at %s.", backupPath))
			}
			current = defaultBundleState()
		}
		if verifyCurrent != nil {
			if cerr := verifyCurrent(current); cerr != nil {
				return cerr
			}
		}

		applyBundleStatePatch(current, patch)
		encoded, err := json.MarshalIndent(current, "", "  ")
		if err != nil {
			return err
		}
		if err := writeFileAtomic(statePath, append(encoded, '\n'), 0o600); err != nil {
			return err
		}
		result = current
		return nil
	})
	return result, err
}

func (s *Server) handleConfigLoad(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		ControlID string `json:"controlID"`
		Path      string `json:"path"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.ControlID == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected controlID.", Code: "usage"}, false)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	ctrl, err := runner.FindConfigEditorControl(snap.manifest, body.ControlID)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: err.Error(), Code: "not_found"}, false)
		return
	}
	target, herr := resolveClassicConfigPath(ctrl, body.Path, snap.bundleRoot, s.activeWorkspaceDir(), s.cfg.AppSupportDir)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	isOnlineOnly := s.cfg.IsOnlineOnlyPath
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	if err := runner.CheckOnlineOnlyPath(r.Context(), target, snap.bundleRoot, isOnlineOnly); err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "Settings file is online-only and has not been downloaded locally.", Code: "online_only"}, false)
		return
	}
	doc, err := s.readCachedConfigTOMLDoc(target)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read config file.", Code: "config_read_failed"}, false)
		return
	}
	values := make(map[string]any, len(ctrl.Settings))
	for _, setting := range ctrl.Settings {
		key := setting.Key
		if key == "" {
			key = setting.ID
		}
		if val, exists := doc[key]; exists {
			values[key] = val
		} else if setting.Value != nil {
			values[key] = setting.Value
		} else {
			values[key] = ""
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"path":     target,
		"values":   values,
		"warnings": []string{},
	})
}

func (s *Server) handleConfigSave(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		ControlID string         `json:"controlID"`
		Path      string         `json:"path"`
		Values    map[string]any `json:"values"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.ControlID == "" || body.Values == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected controlID and values.", Code: "usage"}, false)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	ctrl, err := runner.FindConfigEditorControl(snap.manifest, body.ControlID)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: err.Error(), Code: "not_found"}, false)
		return
	}
	wsDir := s.activeWorkspaceDir()
	target, herr := resolveClassicConfigPath(ctrl, body.Path, snap.bundleRoot, wsDir, s.cfg.AppSupportDir)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	updates := make(map[string]any)
	for _, setting := range ctrl.Settings {
		key := setting.Key
		if key == "" {
			key = setting.ID
		}
		var val any
		var found bool
		for _, candidate := range []string{key, setting.ID, ctrl.ID + "." + setting.ID} {
			if v, ok := body.Values[candidate]; ok {
				val = v
				found = true
				break
			}
		}
		if !found {
			continue
		}
		if setting.Kind == "path" {
			if sv, ok := val.(string); ok {
				val = runner.ExpandPathTokens(sv, snap.bundleRoot, wsDir, s.cfg.AppSupportDir, target)
			}
		}
		if setting.Kind == "toggle" {
			switch tv := val.(type) {
			case bool:
				val = tv
			case string:
				switch strings.ToLower(strings.TrimSpace(tv)) {
				case "true":
					val = true
				case "false", "":
					val = false
				default:
					writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: fmt.Sprintf("Invalid boolean value for %s.", key), Code: "usage"}, false)
					return
				}
			default:
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: fmt.Sprintf("Invalid boolean value for %s.", key), Code: "usage"}, false)
				return
			}
		}
		updates[key] = val
	}

	isOnlineOnly := s.cfg.IsOnlineOnlyPath
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}

	err = auth.WithSettingsFileLock(target, func(lockedTarget string) error {
		// Re-authorize the canonical locked target inside the lock in case a symlink changed concurrently.
		if herr := authorizeCanonicalConfigTarget(ctrl, lockedTarget, snap.bundleRoot, wsDir, s.cfg.AppSupportDir); herr != nil {
			return herr
		}
		if oerr := runner.CheckOnlineOnlyPath(r.Context(), lockedTarget, snap.bundleRoot, isOnlineOnly); oerr != nil {
			return &auth.HTTPError{Status: http.StatusConflict, Message: "Settings file is online-only and has not been downloaded locally.", Code: "online_only"}
		}
		doc, rerr := readConfigTOMLDoc(lockedTarget)
		if rerr != nil {
			return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Refusing to update malformed config file.", Code: "config_read_failed"}
		}
		if _, ok := updates["mygenomes_library"]; ok {
			delete(doc, "dataset_library")
			delete(doc, "genome_library")
		}
		for k, v := range updates {
			doc[k] = v
		}
		return writeConfigTOMLDocAtomically(lockedTarget, doc)
	})
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}

	writeJSON(w, http.StatusOK, map[string]any{
		"path":     target,
		"keyCount": len(updates),
		"values":   updates,
	})
}

func isPreviousConfigPath(ctrl *runner.ControlSpec, requested, bundleRoot, usersWorkspace, appSupport string) bool {
	if ctrl == nil || ctrl.ConfigFile == nil {
		return false
	}
	cleanReq := filepath.Clean(requested)
	for _, prev := range ctrl.ConfigFile.PreviousPaths {
		exp := runner.ExpandPathTokens(prev, bundleRoot, usersWorkspace, appSupport, "")
		if !filepath.IsAbs(exp) {
			exp = filepath.Join(bundleRoot, exp)
		}
		if filepath.Clean(exp) == cleanReq {
			return true
		}
	}
	return false
}

func declaredConfigPath(ctrl *runner.ControlSpec, bundleRoot, usersWorkspace, appSupport string) (string, *auth.HTTPError) {
	if ctrl == nil || ctrl.ConfigFile == nil || strings.TrimSpace(ctrl.ConfigFile.Path) == "" {
		return "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "Settings editor has no configFile.", Code: "usage"}
	}
	declaredExpanded := runner.ExpandPathTokens(ctrl.ConfigFile.Path, bundleRoot, usersWorkspace, appSupport, "")
	if !filepath.IsAbs(declaredExpanded) {
		declaredExpanded = filepath.Join(bundleRoot, declaredExpanded)
	}
	return filepath.Clean(declaredExpanded), nil
}

func authorizeCanonicalConfigTarget(ctrl *runner.ControlSpec, canonicalTarget, bundleRoot, usersWorkspace, appSupport string) *auth.HTTPError {
	declared, herr := declaredConfigPath(ctrl, bundleRoot, usersWorkspace, appSupport)
	if herr != nil {
		return herr
	}
	declaredCanonical, err := auth.RealPathAllowingMissing(declared)
	if err != nil {
		return &auth.HTTPError{Status: http.StatusForbidden, Message: "Could not resolve declared settings file path.", Code: "forbidden"}
	}
	cleanTarget := filepath.Clean(canonicalTarget)
	if cleanTarget == declaredCanonical {
		return nil
	}
	declaredExt := strings.ToLower(filepath.Ext(declared))
	// Allow NO extension override for extensionless path declarations.
	if declaredExt == "" {
		return &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: "Settings file must use the bundle-declared path.",
			Code:    "forbidden",
		}
	}
	if strings.ToLower(filepath.Ext(cleanTarget)) != declaredExt {
		return &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: fmt.Sprintf("Settings file must use the %s extension.", declaredExt),
			Code:    "forbidden",
		}
	}
	return nil
}

func resolveClassicConfigPath(ctrl *runner.ControlSpec, requestedPath, bundleRoot, usersWorkspace, appSupport string) (string, *auth.HTTPError) {
	declared, herr := declaredConfigPath(ctrl, bundleRoot, usersWorkspace, appSupport)
	if herr != nil {
		return "", herr
	}
	if strings.TrimSpace(requestedPath) == "" {
		return declared, nil
	}
	reqExpanded := runner.ExpandPathTokens(requestedPath, bundleRoot, usersWorkspace, appSupport, "")
	if !filepath.IsAbs(reqExpanded) {
		reqExpanded = filepath.Join(bundleRoot, reqExpanded)
	}
	reqClean := filepath.Clean(reqExpanded)
	if reqClean == declared || isPreviousConfigPath(ctrl, reqClean, bundleRoot, usersWorkspace, appSupport) {
		return declared, nil
	}

	declaredExt := strings.ToLower(filepath.Ext(declared))
	// Reject ANY override when declared file has no extension.
	if declaredExt == "" {
		return "", &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: "Settings file must use the bundle-declared path.",
			Code:    "forbidden",
		}
	}
	if strings.ToLower(filepath.Ext(reqClean)) != declaredExt {
		return "", &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: fmt.Sprintf("Settings file must use the %s extension.", declaredExt),
			Code:    "forbidden",
		}
	}
	// Authorize the canonical target behind any symlinks BEFORE reading or writing.
	reqCanonical, err := auth.RealPathAllowingMissing(reqClean)
	if err != nil {
		return "", &auth.HTTPError{Status: http.StatusForbidden, Message: "Could not resolve settings file path.", Code: "forbidden"}
	}
	if herr := authorizeCanonicalConfigTarget(ctrl, reqCanonical, bundleRoot, usersWorkspace, appSupport); herr != nil {
		return "", herr
	}
	return reqCanonical, nil
}
