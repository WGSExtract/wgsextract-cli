package jobs

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	// MaxFinishedJobs bounds the in-memory finished job cache.
	MaxFinishedJobs = 128
	// DefaultCancelGrace is the grace period before force-killing a cancelled job.
	DefaultCancelGrace = 30 * time.Second
	// DefaultKillGrace bounds SIGTERM -> SIGKILL escalation during process-tree termination.
	DefaultKillGrace = 3 * time.Second
	// removeBusyTimeout bounds waiting for an in-flight finish save before history removal.
	removeBusyTimeout = 5 * time.Second
	// stdoutDrainGraceAfterExit bounds waiting for stdout EOF after worker process exits.
	stdoutDrainGraceAfterExit = 2 * time.Second
)

// ManagerOptions configures a native Go JobManager.
type ManagerOptions struct {
	// StateDir is the base daemon state directory; jobs are stored in <StateDir>/jobs/.
	StateDir string
	// JobsDir directly specifies the jobs storage directory (takes precedence over StateDir).
	JobsDir string
	// ConfigPath is passed to worker.py as "config" (non-empty only for explicit --config overrides).
	ConfigPath string
	// WorkspaceDir is passed to worker.py as "workspace_dir" during default discovery
	// (when ConfigPath is empty) so workers layer workspaceDir/config.toml over active legacy config.
	WorkspaceDir string
	// DefaultOutdir is used to derive write-conflict folders when params omit outdir.
	DefaultOutdir string
	// Allowed restricts paths visible to workers (nil means unrestricted).
	Allowed []string
	// MaxJobs bounds concurrent analysis jobs (default 1).
	MaxJobs int
	// MaxDownloads bounds concurrent download jobs (default 3).
	MaxDownloads int
	// HistoryPolicy configures history retention (defaults to 100 jobs / 64 MiB).
	HistoryPolicy HistoryPolicy
	// MaxLogBytes caps each job's <id>.log file (default 16 MiB).
	MaxLogBytes int64
	// MaxProtocolLineBytes caps a single stdout JSONL line from a worker (default 4 MiB).
	MaxProtocolLineBytes int
	// CancelGrace bounds how long a cancelled worker gets before process-tree kill (default 30s).
	CancelGrace time.Duration
	// KillGrace bounds SIGTERM -> SIGKILL escalation during process-tree kill (default 3s).
	KillGrace time.Duration
	// SubscriberBuffer sets per-SSE-subscriber channel capacity (default 64).
	SubscriberBuffer int
	// Debug enables worker debug logging.
	Debug bool
	// Card sets the default result-card preference for workers.
	Card *bool
	// WorkingCopyOverrides is forwarded verbatim to worker.py.
	WorkingCopyOverrides map[string]any
	// Spawner launches worker processes; defaults to ExecWorkerSpawner.
	Spawner WorkerSpawner
	// DesktopDataDir optionally overrides StandardDesktopDataDir() for workspace-activity leases (mainly for tests).
	DesktopDataDir string
	// ServerActivityDir optionally overrides DefaultServerActivityDir() for cross-server job admission leases (mainly for tests).
	ServerActivityDir string
	// Now injects the clock for deterministic tests.
	Now func() time.Time
}

// SubmitRequest defines a new job submission to Manager.Submit.
type SubmitRequest struct {
	ID                   string
	Op                   string
	Kind                 Kind
	Params               map[string]any
	WriteFolders         []string
	Card                 *bool
	RerunOf              string
	BatchMember          bool
	IsolatedOutdir       bool
	ApprovedDownloadPlan *string
	ApprovedOnlineOnly   []string
	ConversionEvidence   map[string]any
	CheckRemoveSource    func(paths []string) error
	Origin               *JobOrigin
	WorkspaceLease       string
	HeldWorkspaceLease   *WorkspaceLease
}

type managedJob struct {
	rec                  *JobRecord
	writeFolders         []string
	approvedDownloadPlan *string
	approvedOnlineOnly   []string
	conversionEvidence   map[string]any
	conversionSignature  string
	workspaceLease       string
	heldWorkspace        *WorkspaceLease
	heldAdmission        *AdmissionLease
	doneCh               chan struct{}
	doneOnce             sync.Once
}

func (mj *managedJob) releaseLeases() {
	if mj == nil {
		return
	}
	if mj.heldAdmission != nil {
		mj.heldAdmission.Release()
	}
	if mj.heldWorkspace != nil {
		mj.heldWorkspace.Release()
	}
}

func (mj *managedJob) markDone() {
	mj.doneOnce.Do(func() {
		close(mj.doneCh)
	})
}

type activeWorker struct {
	stdinLock  chan struct{}
	worker     WorkerProcess
	stdinGone  bool
	cancelCh   chan struct{}
	doneCh     chan struct{}
	doneOnce   sync.Once
	stopOnce   sync.Once
	cancelSent bool
}

func newActiveWorker() *activeWorker {
	lock := make(chan struct{}, 1)
	lock <- struct{}{}
	return &activeWorker{
		stdinLock: lock,
		cancelCh:  make(chan struct{}),
		doneCh:    make(chan struct{}),
	}
}

func (aw *activeWorker) markDone() {
	aw.doneOnce.Do(func() {
		close(aw.doneCh)
	})
}

// Manager schedules, runs, tracks, persists, and cancels jobs with native Go concurrency
// and real-time SSE fan-out via EventHub.
type Manager struct {
	opts        ManagerOptions
	jobsDir     string
	now         func() time.Time
	spawner     WorkerSpawner
	spawnCtx    context.Context
	spawnCancel context.CancelFunc
	ownerLock   *ownerLock
	history     *HistoryStore
	hub         *EventHub

	configFingerprint    func() ConfigFingerprints
	configFingerprintGen uint64
	mu                   sync.Mutex
	cond                 *sync.Cond
	closing              bool
	jobs                 map[string]*managedJob
	queue                []string
	active               map[string]*activeWorker
	cancelling           map[string]struct{}
	submitting           map[string]struct{}
	conversions          *conversionGuard
	removing             map[string]struct{}
	finishing            map[string]struct{}
	saving               map[string]struct{}
	unsaved              map[string]*JobRecord
	unsavedCoverage      map[string]*CoverageReceipt
	unsavedCoverageIndex map[coverageIndexKey]map[string]*CoverageReceipt
	unsavedSex           map[string]*SexReceipt
	unsavedSexIndex      map[coverageIndexKey]map[string]*SexReceipt
	finished             []string
	// seq is a mutex-guarded monotonic counter seeded from HistoryStore.MaxSeq() on startup.
	// Cross-restart monotonicity is relative to surviving persisted records on disk, which
	// guarantees a strict total order across all surviving jobs (if all history records are
	// deleted and the daemon restarts, sequences restart from 1 on the empty history).
	seq uint64

	allowedMu      sync.RWMutex
	allowed        []string
	dynamicAllowed bool

	wg          sync.WaitGroup
	closeOnce   sync.Once
	closeErr    error
	finishedGen atomic.Uint64

	// Optional white-box test hooks (nil in production).
	onBatchRecordSaved             func(index int, jobID string)
	onBeforeBatchRollback          func()
	onAfterPendingCoverageSnapshot func()
	onAfterHistoryRemove           func()
}

// NewManager creates a JobManager, claims exclusive kernel ownership of <stateDir>/jobs/
// via owner.guard, recovers any orphaned queued/running records as interrupted, and initializes EventHub.
func NewManager(opts ManagerOptions) (*Manager, error) {
	jobsDir := opts.JobsDir
	if jobsDir == "" {
		if opts.StateDir == "" {
			return nil, errors.New("jobs manager requires StateDir or JobsDir")
		}
		jobsDir = filepath.Join(opts.StateDir, "jobs")
	}
	if opts.MaxJobs <= 0 {
		opts.MaxJobs = 1
	}
	if opts.MaxDownloads <= 0 {
		opts.MaxDownloads = 3
	}
	if opts.MaxLogBytes <= 0 {
		opts.MaxLogBytes = DefaultMaxLogBytes
	}
	if opts.MaxProtocolLineBytes <= 0 {
		opts.MaxProtocolLineBytes = DefaultMaxProtocolLineBytes
	}
	if opts.CancelGrace <= 0 {
		opts.CancelGrace = DefaultCancelGrace
	}
	if opts.KillGrace <= 0 {
		opts.KillGrace = DefaultKillGrace
	}
	if opts.SubscriberBuffer <= 0 {
		opts.SubscriberBuffer = DefaultSubscriberBuffer
	}
	if opts.Now == nil {
		opts.Now = time.Now
	}
	if opts.Spawner == nil {
		opts.Spawner = &ExecWorkerSpawner{}
	}
	if opts.Allowed != nil {
		if err := ValidateAllowedRoots(opts.Allowed); err != nil {
			return nil, err
		}
		cp := make([]string, len(opts.Allowed))
		copy(cp, opts.Allowed)
		opts.Allowed = cp
	}

	lock, err := acquireOwnerLock(jobsDir)
	if err != nil {
		return nil, err
	}

	history, err := newHistoryStore(jobsDir, opts.HistoryPolicy, opts.Allowed, opts.MaxLogBytes, opts.Now)
	if err != nil {
		lock.Release()
		return nil, err
	}

	hub := NewEventHub(EventHubOptions{
		MaxHistoryPerJob: MaxJobEvents,
		SubscriberBuffer: opts.SubscriberBuffer,
	})

	convGuard, cerr := newConversionGuard()
	if cerr != nil {
		lock.Release()
		return nil, cerr
	}

	m := &Manager{
		opts:                 opts,
		jobsDir:              jobsDir,
		now:                  opts.Now,
		spawner:              opts.Spawner,
		ownerLock:            lock,
		history:              history,
		hub:                  hub,
		allowed:              opts.Allowed,
		jobs:                 make(map[string]*managedJob),
		active:               make(map[string]*activeWorker),
		cancelling:           make(map[string]struct{}),
		submitting:           make(map[string]struct{}),
		conversions:          convGuard,
		removing:             make(map[string]struct{}),
		finishing:            make(map[string]struct{}),
		saving:               make(map[string]struct{}),
		unsaved:              make(map[string]*JobRecord),
		unsavedCoverage:      make(map[string]*CoverageReceipt),
		unsavedCoverageIndex: make(map[coverageIndexKey]map[string]*CoverageReceipt),
		unsavedSex:           make(map[string]*SexReceipt),
		unsavedSexIndex:      make(map[coverageIndexKey]map[string]*SexReceipt),
		seq:                  history.MaxSeq(),
	}
	m.spawnCtx, m.spawnCancel = context.WithCancel(context.Background())
	m.cond = sync.NewCond(&m.mu)
	// Run an initial history retention pass on startup.
	m.history.Prune(m.canReleaseHistory, m.historyRemoved)
	return m, nil
}

// JobsDir returns the directory storing durable job records and logs.
func (m *Manager) JobsDir() string { return m.jobsDir }

// HasActiveJobs reports whether any job is currently running, queued, or being admitted.
func (m *Manager) HasActiveJobs() bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.active) > 0 || len(m.queue) > 0 || len(m.submitting) > 0
}

func relocatePrefixPath(p, oldRoot, newRoot string) string {
	if p == "" || oldRoot == "" || newRoot == "" {
		return p
	}
	cleanP := filepath.Clean(p)
	cleanOld := filepath.Clean(oldRoot)
	cleanNew := filepath.Clean(newRoot)
	if cleanP == cleanOld {
		return cleanNew
	}
	rel, err := filepath.Rel(cleanOld, cleanP)
	if err != nil || rel == "." || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return p
	}
	return filepath.Join(cleanNew, rel)
}

// RelocateOptions returns a copy of this Manager's ManagerOptions with paths
// inside oldRoot rewritten to newRoot (or unchanged if oldRoot/newRoot are empty).
func (m *Manager) RelocateOptions(oldRoot, newRoot string) ManagerOptions {
	opts := m.opts
	opts.JobsDir = relocatePrefixPath(m.jobsDir, oldRoot, newRoot)
	opts.StateDir = relocatePrefixPath(opts.StateDir, oldRoot, newRoot)
	opts.ConfigPath = relocatePrefixPath(opts.ConfigPath, oldRoot, newRoot)
	opts.WorkspaceDir = relocatePrefixPath(opts.WorkspaceDir, oldRoot, newRoot)
	opts.DefaultOutdir = relocatePrefixPath(opts.DefaultOutdir, oldRoot, newRoot)
	if allowed := m.Allowed(); allowed != nil {
		relocated := make([]string, len(allowed))
		for i, root := range allowed {
			relocated[i] = relocatePrefixPath(root, oldRoot, newRoot)
		}
		opts.Allowed = relocated
	}
	return opts
}

// Events returns the underlying SSE EventHub.
func (m *Manager) Events() *EventHub { return m.hub }

// History returns the persistent HistoryStore.
func (m *Manager) History() *HistoryStore { return m.history }

// RecoveredIDs returns the IDs of orphaned jobs recovered as failed at startup.
func (m *Manager) RecoveredIDs() []string { return m.history.RecoveredIDs() }

// HistoryUsage reports saved history count, byte footprint, and retention policy.
func (m *Manager) HistoryUsage() JobHistoryUsage { return m.history.Usage() }

// FinishedGeneration returns a monotonically increasing counter bumped whenever
// any job transitions to a terminal status or finished history records are removed/pruned
// (used for immediate library cache invalidation).
func (m *Manager) FinishedGeneration() uint64 { return m.finishedGen.Load() }

func (m *Manager) setUnsavedLocked(rec *JobRecord) {
	if rec == nil {
		return
	}
	m.deleteUnsavedLocked(rec.ID)
	m.unsaved[rec.ID] = rec
	if rec.Status != StatusSucceeded {
		return
	}
	if rec.Op == CoverageOp {
		receipt := ExtractCoverageReceipt(rec, 0, true)
		if receipt != nil && receipt.Summary.Scope == "whole_file" && receipt.Summary.MeanDepth != nil {
			if key, ok := coverageReceiptIndexKey(receipt); ok {
				m.unsavedCoverage[rec.ID] = receipt
				bucket := m.unsavedCoverageIndex[key]
				if bucket == nil {
					bucket = make(map[string]*CoverageReceipt)
					m.unsavedCoverageIndex[key] = bucket
				}
				bucket[rec.ID] = receipt
			}
		}
	}
	if rec.Op == DetectSexOp {
		receipt := ExtractSexReceipt(rec, 0, true)
		if receipt != nil {
			if key, ok := sexReceiptIndexKey(receipt); ok {
				m.unsavedSex[rec.ID] = receipt
				bucket := m.unsavedSexIndex[key]
				if bucket == nil {
					bucket = make(map[string]*SexReceipt)
					m.unsavedSexIndex[key] = bucket
				}
				bucket[rec.ID] = receipt
			}
		}
	}
}

func (m *Manager) deleteUnsavedLocked(id string) {
	delete(m.unsaved, id)
	if receipt, ok := m.unsavedCoverage[id]; ok {
		delete(m.unsavedCoverage, id)
		if key, ok := coverageReceiptIndexKey(receipt); ok {
			if bucket := m.unsavedCoverageIndex[key]; bucket != nil {
				delete(bucket, id)
				if len(bucket) == 0 {
					delete(m.unsavedCoverageIndex, key)
				}
			}
		}
	}
	if receipt, ok := m.unsavedSex[id]; ok {
		delete(m.unsavedSex, id)
		if key, ok := sexReceiptIndexKey(receipt); ok {
			if bucket := m.unsavedSexIndex[key]; bucket != nil {
				delete(bucket, id)
				if len(bucket) == 0 {
					delete(m.unsavedSexIndex, key)
				}
			}
		}
	}
}

// MatchWholeFileCoverageCandidates queries indexed pending in-memory records FIRST,
// then durable history, deduplicating candidates per target without losing receipts
// across the pending-to-durable handoff and without cloning JobRecord or CoverageSummary.
func (m *Manager) MatchWholeFileCoverageCandidates(
	targets []CoverageQueryTarget,
	mtimeMatches func(fileMtimeNs, receiptMtimeNs int64) bool,
	maxDigests int,
) map[string][]CoverageCandidate {
	if m == nil || len(targets) == 0 || maxDigests <= 0 {
		return nil
	}
	authByTarget := make([]map[string]struct{}, len(targets))
	for i, t := range targets {
		authByTarget[i] = targetAuthorizedPaths(t)
	}

	var pendingOut map[string][]CoverageCandidate
	m.mu.Lock()
	if len(m.unsavedCoverageIndex) > 0 {
		for i, t := range targets {
			authPaths := authByTarget[i]
			if len(authPaths) == 0 {
				continue
			}
			sel := coverageTopDigests{limit: maxDigests}
			for p := range authPaths {
				bucket := m.unsavedCoverageIndex[coverageIndexKey{path: p, sizeBytes: t.SizeBytes}]
				for _, receipt := range bucket {
					if coverageReceiptMatchesTarget(receipt, t, authPaths, mtimeMatches) {
						sel.consider(receipt.candidate())
					}
				}
			}
			if len(sel.items) > 0 {
				if pendingOut == nil {
					pendingOut = make(map[string][]CoverageCandidate)
				}
				pendingOut[t.Key] = sel.items
			}
		}
	}
	hook := m.onAfterPendingCoverageSnapshot
	m.mu.Unlock()

	if hook != nil {
		hook()
	}

	durableOut := m.history.MatchWholeFileCoverageCandidates(targets, mtimeMatches, maxDigests)
	if len(pendingOut) == 0 {
		return durableOut
	}
	if len(durableOut) == 0 {
		return pendingOut
	}

	out := durableOut
	for key, pItems := range pendingOut {
		sel := coverageTopDigests{limit: maxDigests}
		for _, existing := range out[key] {
			sel.consider(existing)
		}
		for _, cand := range pItems {
			sel.consider(cand)
		}
		if len(sel.items) > 0 {
			out[key] = sel.items
		}
	}
	return out
}

// WholeFileCoverageSummaries clones CoverageSummary only for the requested winning job IDs.
func (m *Manager) WholeFileCoverageSummaries(jobIDs []string) map[string]CoverageSummary {
	if m == nil || len(jobIDs) == 0 {
		return nil
	}
	out := make(map[string]CoverageSummary, len(jobIDs))
	var missing []string

	m.mu.Lock()
	for _, id := range jobIDs {
		if _, dup := out[id]; dup {
			continue
		}
		if receipt := m.unsavedCoverage[id]; receipt != nil &&
			receipt.Summary.Scope == "whole_file" && receipt.Summary.MeanDepth != nil {
			out[id] = receipt.Summary.Clone()
			continue
		}
		missing = append(missing, id)
	}
	m.mu.Unlock()

	if len(missing) > 0 {
		for id, summary := range m.history.WholeFileCoverageSummaries(missing) {
			out[id] = summary
		}
	}
	return out
}

// MatchSexCandidates queries indexed pending in-memory records FIRST, then durable
// history, deduplicating candidates per target without losing receipts across the
// pending-to-durable handoff.
func (m *Manager) MatchSexCandidates(
	targets []CoverageQueryTarget,
	mtimeMatches func(fileMtimeNs, receiptMtimeNs int64) bool,
	maxDigests int,
) map[string][]SexCandidate {
	if m == nil || len(targets) == 0 || maxDigests <= 0 {
		return nil
	}
	authByTarget := make([]map[string]struct{}, len(targets))
	for i, t := range targets {
		authByTarget[i] = targetAuthorizedPaths(t)
	}

	var pendingOut map[string][]SexCandidate
	m.mu.Lock()
	if len(m.unsavedSexIndex) > 0 {
		for i, t := range targets {
			authPaths := authByTarget[i]
			if len(authPaths) == 0 {
				continue
			}
			sel := sexTopDigests{limit: maxDigests}
			for p := range authPaths {
				bucket := m.unsavedSexIndex[coverageIndexKey{path: p, sizeBytes: t.SizeBytes}]
				for _, receipt := range bucket {
					if sexReceiptMatchesTarget(receipt, t, authPaths, mtimeMatches) {
						sel.consider(receipt.candidate())
					}
				}
			}
			if len(sel.items) > 0 {
				if pendingOut == nil {
					pendingOut = make(map[string][]SexCandidate)
				}
				pendingOut[t.Key] = sel.items
			}
		}
	}
	m.mu.Unlock()

	durableOut := m.history.MatchSexCandidates(targets, mtimeMatches, maxDigests)
	if len(pendingOut) == 0 {
		return durableOut
	}
	if len(durableOut) == 0 {
		return pendingOut
	}

	out := durableOut
	for key, pItems := range pendingOut {
		sel := sexTopDigests{limit: maxDigests}
		for _, existing := range out[key] {
			sel.consider(existing)
		}
		for _, cand := range pItems {
			sel.consider(cand)
		}
		if len(sel.items) > 0 {
			out[key] = sel.items
		}
	}
	return out
}

// SexEvidences returns verified observed SexEvidence only for the requested winning job IDs.
func (m *Manager) SexEvidences(jobIDs []string) map[string]SexEvidence {
	if m == nil || len(jobIDs) == 0 {
		return nil
	}
	out := make(map[string]SexEvidence, len(jobIDs))
	var missing []string

	m.mu.Lock()
	for _, id := range jobIDs {
		if _, dup := out[id]; dup {
			continue
		}
		if receipt := m.unsavedSex[id]; receipt != nil &&
			receipt.Evidence.Supported() && !receipt.Evidence.Declared {
			out[id] = receipt.Evidence
			continue
		}
		missing = append(missing, id)
	}
	m.mu.Unlock()

	if len(missing) > 0 {
		for id, ev := range m.history.SexEvidences(missing) {
			out[id] = ev
		}
	}
	return out
}

// Allowed returns a defensive copy of the configured allowed roots, preserving nil (unrestricted)
// vs non-nil empty []string{} (deny all).
func (m *Manager) Allowed() []string {
	m.allowedMu.RLock()
	defer m.allowedMu.RUnlock()
	if m.allowed == nil {
		return nil
	}
	cp := make([]string, len(m.allowed))
	copy(cp, m.allowed)
	return cp
}

// SetAllowed updates the manager's live allowed roots without restarting the daemon.
func (m *Manager) SetAllowed(roots []string) {
	var cp []string
	if roots != nil {
		cp = make([]string, len(roots))
		copy(cp, roots)
	}
	m.allowedMu.Lock()
	m.allowed = cp
	m.dynamicAllowed = true
	m.allowedMu.Unlock()
}

// HasDynamicAllowed reports whether SetAllowed has published an updated root policy.
func (m *Manager) HasDynamicAllowed() bool {
	m.allowedMu.RLock()
	defer m.allowedMu.RUnlock()
	return m.dynamicAllowed
}

// ConfigPath returns the configured config.toml path forwarded to workers and preflight.
func (m *Manager) ConfigPath() string { return m.opts.ConfigPath }

// SetConfigFingerprint supplies the configuration identity captured when a queued job starts.
// Calls run concurrently without the manager lock and may outlive a cancelled job or Close.
func (m *Manager) SetConfigFingerprint(capture func() ConfigFingerprints) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.configFingerprint = capture
	m.configFingerprintGen++
}

// CheckJobIDAvailable validates that id is a valid UUIDv4 not currently in use in memory or disk history.
func (m *Manager) CheckJobIDAvailable(id string) error {
	if err := RequireUUIDv4(id); err != nil {
		return err
	}
	m.mu.Lock()
	if m.closing {
		m.mu.Unlock()
		return &RequestError{Status: http.StatusServiceUnavailable, Code: "stopping", Message: "The server is stopping."}
	}
	_, inJobs := m.jobs[id]
	_, inSub := m.submitting[id]
	_, inRem := m.removing[id]
	m.mu.Unlock()
	if inJobs || inSub || inRem {
		return &RequestError{Status: http.StatusConflict, Code: "job_id_in_use", Message: "Job ID is already in use."}
	}
	return m.history.CheckSavedID(id)
}

// DefaultOutdir returns the configured default output directory.
func (m *Manager) DefaultOutdir() string { return m.opts.DefaultOutdir }

// HoldWorkspace acquires a workspace-activity lease in this manager's configured desktop data directory.
func (m *Manager) HoldWorkspace() (*WorkspaceLease, error) {
	if m != nil && m.opts.DesktopDataDir != "" {
		return HoldWorkspaceInDir(m.opts.DesktopDataDir)
	}
	return HoldWorkspace()
}

func (m *Manager) acquireJobAdmission(exclusive bool) (*AdmissionLease, error) {
	if m != nil && m.opts.ServerActivityDir != "" {
		return AcquireJobAdmissionInDir(m.opts.ServerActivityDir, exclusive)
	}
	return AcquireJobAdmission(exclusive)
}

// CloneEphemeralOptions builds ManagerOptions for an isolated ephemeral Manager
// (such as an MCP session manager) that inherits spawner, path scope, config, and lease
// directories from m while using a separate temporary JobsDir and optional Card override.
func (m *Manager) CloneEphemeralOptions(tempJobsDir string, cardOverride *bool) ManagerOptions {
	opts := m.opts
	opts.StateDir = ""
	opts.JobsDir = tempJobsDir
	opts.Allowed = m.Allowed()
	opts.WorkingCopyOverrides = cloneMap(m.opts.WorkingCopyOverrides)
	if cardOverride != nil {
		opts.Card = cloneBoolPtr(cardOverride)
	} else {
		opts.Card = cloneBoolPtr(m.opts.Card)
	}
	return opts
}

// PreflightContext constructs a PreflightContext reflecting this manager's settings,
// preserving nil vs non-nil empty Allowed semantics.
func (m *Manager) PreflightContext(allowDestructive, allowRefRemoval bool) PreflightContext {
	wsDir := ""
	if m.opts.ConfigPath == "" {
		wsDir = m.opts.WorkspaceDir
	}
	return PreflightContext{
		Allowed:               m.Allowed(),
		AllowDestructive:      allowDestructive,
		AllowReferenceRemoval: allowRefRemoval,
		ConfigPath:            m.opts.ConfigPath,
		WorkspaceDir:          wsDir,
		DefaultOutdir:         m.opts.DefaultOutdir,
		JobsDir:               m.jobsDir,
		WorkingCopyOverrides:  cloneMap(m.opts.WorkingCopyOverrides),
	}
}

// Submit validates, persists, queues (or immediately starts for queries), and returns the job snapshot.
func (m *Manager) Submit(req SubmitRequest) (*JobSnapshot, error) {
	wsLease := req.HeldWorkspaceLease
	var admLease *AdmissionLease
	var jobID string
	reserved := false
	savedRecord := false
	admitted := false
	defer func() {
		if !admitted {
			if savedRecord && jobID != "" {
				m.history.RemoveUnadmittedRecord(jobID)
			}
			if admLease != nil {
				admLease.Release()
			}
			if wsLease != nil {
				wsLease.Release()
			}
		}
		if reserved {
			m.mu.Lock()
			delete(m.submitting, jobID)
			if !admitted {
				m.conversions.releaseLocked(jobID)
			}
			m.cond.Broadcast()
			m.mu.Unlock()
			m.wg.Done()
		}
	}()

	if strings.TrimSpace(req.Op) == "" {
		return nil, &RequestError{Status: http.StatusBadRequest, Code: "usage", Message: "Operation name is required."}
	}
	kind := req.Kind
	if kind == "" {
		kind = KindJob
	}
	if kind != KindJob && kind != KindQuery {
		return nil, &RequestError{Status: http.StatusBadRequest, Code: "usage", Message: "Invalid job kind."}
	}

	jobID = req.ID
	if jobID != "" {
		if err := RequireUUIDv4(jobID); err != nil {
			return nil, err
		}
	} else {
		var err error
		jobID, err = m.generateJobID()
		if err != nil {
			return nil, err
		}
	}

	if wsLease == nil && req.WorkspaceLease == "" {
		var err error
		wsLease, err = m.HoldWorkspace()
		if err != nil {
			return nil, err
		}
	}

	m.mu.Lock()
	if m.closing {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "stopping", Message: "The server is stopping."}
	}
	if _, exists := m.jobs[jobID]; exists {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusConflict, Code: "job_id_in_use", Message: "Job ID is already in use."}
	}
	if _, sub := m.submitting[jobID]; sub {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusConflict, Code: "job_id_in_use", Message: "Job ID is already in use."}
	}
	if _, rem := m.removing[jobID]; rem {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusConflict, Code: "job_id_in_use", Message: "Job ID is already in use."}
	}
	busy := len(m.submitting) > 0 || len(m.active) > 0 || len(m.queue) > 0
	if err := m.conversions.reserveLocked(jobID, req.Op, busy); err != nil {
		m.mu.Unlock()
		return nil, err
	}
	m.submitting[jobID] = struct{}{}
	m.wg.Add(1)
	reserved = true

	conversionEvidence := cloneMap(req.ConversionEvidence)
	if req.Op == VerifyConversionOp || req.Op == RemoveSourceOp {
		ev, cerr := m.conversions.prepareLocked(req.Op, req.Params, m.jobs)
		if cerr != nil {
			m.mu.Unlock()
			return nil, cerr
		}
		conversionEvidence = ev
	}
	m.mu.Unlock()

	if req.Op == RemoveSourceOp {
		sourcePaths := extractConversionSourcePaths(conversionEvidence)
		if len(sourcePaths) == 0 {
			return nil, &RequestError{
				Status:  http.StatusConflict,
				Code:    "verification_required",
				Message: "Use a successful, eligible verification job from this server session.",
			}
		}
		if allowed := m.Allowed(); allowed != nil {
			for _, sp := range sourcePaths {
				if err := checkPathAllowed("source", sp, allowed); err != nil {
					return nil, err
				}
			}
		}
		if req.CheckRemoveSource == nil {
			return nil, &RequestError{
				Status:  http.StatusServiceUnavailable,
				Code:    "library_unavailable",
				Message: "Could not verify library protection for source removal.",
			}
		}
		if err := req.CheckRemoveSource(sourcePaths); err != nil {
			return nil, err
		}
	}

	var admErr error
	admLease, admErr = m.acquireJobAdmission(isExclusiveRemovalOp(req.Op))
	if admErr != nil {
		return nil, admErr
	}

	if err := m.history.CheckSavedID(jobID); err != nil {
		return nil, err
	}

	params := cloneMap(req.Params)
	if params == nil {
		params = map[string]any{}
	}
	var rerunOf *string
	if req.RerunOf != "" {
		r := req.RerunOf
		rerunOf = &r
	}
	m.mu.Lock()
	createdAt := m.now()
	createdSeq := m.nextSeqLocked()
	m.mu.Unlock()
	rec := &JobRecord{
		Schema:         RecordSchema,
		ID:             jobID,
		Op:             req.Op,
		Kind:           kind,
		Params:         params,
		Status:         StatusQueued,
		Created:        JobTimestamp(createdAt),
		CreatedNs:      createdAt.UnixNano(),
		CreatedSeq:     createdSeq,
		Card:           cloneBoolPtr(req.Card),
		ServerPID:      os.Getpid(),
		BatchMember:    req.BatchMember,
		IsolatedOutdir: req.IsolatedOutdir,
		Origin:         req.Origin.Clone(),
		RerunOf:        rerunOf,
	}

	if err := m.history.SaveAdmitted(rec); err != nil {
		return nil, err
	}
	savedRecord = true

	leaseName := req.WorkspaceLease
	if wsLease != nil && wsLease.Name() != "" {
		leaseName = wsLease.Name()
	}
	mj := &managedJob{
		rec:                  rec,
		writeFolders:         normalizeWriteFolders(kind, req.WriteFolders, params, m.opts.DefaultOutdir),
		approvedDownloadPlan: cloneStringPtr(req.ApprovedDownloadPlan),
		approvedOnlineOnly:   append([]string(nil), req.ApprovedOnlineOnly...),
		conversionEvidence:   conversionEvidence,
		workspaceLease:       leaseName,
		heldWorkspace:        wsLease,
		heldAdmission:        admLease,
		doneCh:               make(chan struct{}),
	}

	m.mu.Lock()
	if m.closing {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "stopping", Message: "The server is stopping."}
	}
	admitted = true
	m.jobs[jobID] = mj
	m.publishLocked(mj.rec, JobEvent{
		Type:   "status",
		Time:   rec.Created,
		Status: StatusQueued,
	}, nil)

	if kind == KindQuery {
		m.startLocked(mj)
	} else {
		m.queue = append(m.queue, jobID)
		m.pumpLocked()
	}
	snap := m.snapshotLocked(mj)
	m.mu.Unlock()

	return snap, nil
}

// SubmitBatch atomically validates, reserves, persists, and queues a group of offline
// batch member jobs so no member starts until all members are admitted and any failure
// leaves zero partially admitted jobs behind.
func (m *Manager) SubmitBatch(reqs []SubmitRequest) ([]string, error) {
	if len(reqs) == 0 {
		return nil, &RequestError{Status: http.StatusBadRequest, Code: "usage", Message: "Choose an analysis and 1–128 distinct jobs."}
	}

	ids := make([]string, len(reqs))
	seen := make(map[string]struct{}, len(reqs))
	for i, req := range reqs {
		if strings.TrimSpace(req.Op) == "" {
			return nil, &RequestError{Status: http.StatusBadRequest, Code: "usage", Message: "Operation name is required."}
		}
		if IsGuardedRemovalOrReceiptOp(req.Op) {
			return nil, &RequestError{
				Status:  http.StatusNotImplemented,
				Code:    "not_supported",
				Message: fmt.Sprintf("Guarded operation %q is not yet available in native job-manager mode.", req.Op),
			}
		}
		kind := req.Kind
		if kind == "" {
			kind = KindJob
		}
		if kind != KindJob && kind != KindQuery {
			return nil, &RequestError{Status: http.StatusBadRequest, Code: "usage", Message: "Invalid job kind."}
		}
		if err := RequireUUIDv4(req.ID); err != nil {
			return nil, err
		}
		if _, dup := seen[req.ID]; dup {
			return nil, &RequestError{Status: http.StatusBadRequest, Code: "usage", Message: "Choose an analysis and 1–128 distinct jobs."}
		}
		seen[req.ID] = struct{}{}
		ids[i] = req.ID
	}

	wsLeases := make([]*WorkspaceLease, len(reqs))
	admLeases := make([]*AdmissionLease, len(reqs))
	var savedIDs []string
	reserved := false
	admitted := false
	defer func() {
		if !admitted {
			if m.onBeforeBatchRollback != nil {
				m.onBeforeBatchRollback()
			}
			for _, id := range savedIDs {
				m.history.RemoveUnadmittedRecord(id)
			}
			for _, al := range admLeases {
				if al != nil {
					al.Release()
				}
			}
			for _, wl := range wsLeases {
				if wl != nil {
					wl.Release()
				}
			}
		}
		if reserved {
			m.mu.Lock()
			for _, id := range ids {
				delete(m.submitting, id)
			}
			m.cond.Broadcast()
			m.mu.Unlock()
			m.wg.Done()
		}
	}()

	// Acquire workspace leases for all members up front (transferring any caller-held lease).
	for i, req := range reqs {
		if req.HeldWorkspaceLease != nil {
			wsLeases[i] = req.HeldWorkspaceLease
		} else if req.WorkspaceLease == "" {
			wl, err := m.HoldWorkspace()
			if err != nil {
				return nil, err
			}
			wsLeases[i] = wl
		}
	}

	// Atomically reserve all job IDs in memory before touching disk history.
	m.mu.Lock()
	if m.closing {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "stopping", Message: "The server is stopping."}
	}
	if m.conversions.removalJobID != "" {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusConflict, Code: "in_use", Message: "Guarded removal requires an idle job server."}
	}
	for _, id := range ids {
		if _, exists := m.jobs[id]; exists {
			m.mu.Unlock()
			return nil, &RequestError{Status: http.StatusConflict, Code: "job_id_in_use", Message: "Job ID is already in use."}
		}
		if _, sub := m.submitting[id]; sub {
			m.mu.Unlock()
			return nil, &RequestError{Status: http.StatusConflict, Code: "job_id_in_use", Message: "Job ID is already in use."}
		}
		if _, rem := m.removing[id]; rem {
			m.mu.Unlock()
			return nil, &RequestError{Status: http.StatusConflict, Code: "job_id_in_use", Message: "Job ID is already in use."}
		}
	}
	for _, id := range ids {
		m.submitting[id] = struct{}{}
	}
	m.wg.Add(1)
	reserved = true
	m.mu.Unlock()

	// Acquire admission leases and verify no ID collides with saved history on disk.
	for i, id := range ids {
		al, err := m.acquireJobAdmission(false)
		if err != nil {
			return nil, err
		}
		admLeases[i] = al
		if err := m.history.CheckSavedID(id); err != nil {
			return nil, err
		}
	}

	// Persist all records before publishing any of them to the live queue.
	managed := make([]*managedJob, len(reqs))
	m.mu.Lock()
	createdTime := m.now()
	firstSeq := m.seq + 1
	m.seq += uint64(len(reqs))
	m.mu.Unlock()
	createdAt := JobTimestamp(createdTime)
	createdNs := createdTime.UnixNano()
	for i, req := range reqs {
		kind := req.Kind
		if kind == "" {
			kind = KindJob
		}
		params := cloneMap(req.Params)
		if params == nil {
			params = map[string]any{}
		}
		rec := &JobRecord{
			Schema:         RecordSchema,
			ID:             ids[i],
			Op:             req.Op,
			Kind:           kind,
			Params:         params,
			Status:         StatusQueued,
			Created:        createdAt,
			CreatedNs:      createdNs,
			CreatedSeq:     firstSeq + uint64(i),
			Card:           cloneBoolPtr(req.Card),
			ServerPID:      os.Getpid(),
			BatchMember:    true,
			IsolatedOutdir: req.IsolatedOutdir,
			Origin:         req.Origin.Clone(),
		}
		if err := m.history.SaveAdmitted(rec); err != nil {
			return nil, err
		}
		savedIDs = append(savedIDs, ids[i])
		if m.onBatchRecordSaved != nil {
			m.onBatchRecordSaved(i, ids[i])
		}

		leaseName := req.WorkspaceLease
		if wsLeases[i] != nil && wsLeases[i].Name() != "" {
			leaseName = wsLeases[i].Name()
		}
		managed[i] = &managedJob{
			rec:                  rec,
			writeFolders:         normalizeWriteFolders(kind, req.WriteFolders, params, m.opts.DefaultOutdir),
			approvedDownloadPlan: cloneStringPtr(req.ApprovedDownloadPlan),
			approvedOnlineOnly:   append([]string(nil), req.ApprovedOnlineOnly...),
			conversionEvidence:   cloneMap(req.ConversionEvidence),
			workspaceLease:       leaseName,
			heldWorkspace:        wsLeases[i],
			heldAdmission:        admLeases[i],
			doneCh:               make(chan struct{}),
		}
	}

	m.mu.Lock()
	if m.closing {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "stopping", Message: "The server is stopping."}
	}
	admitted = true
	for _, mj := range managed {
		m.jobs[mj.rec.ID] = mj
		m.publishLocked(mj.rec, JobEvent{
			Type:   "status",
			Time:   mj.rec.Created,
			Status: StatusQueued,
		}, nil)
		if mj.rec.Kind == KindQuery {
			m.startLocked(mj)
		} else {
			m.queue = append(m.queue, mj.rec.ID)
		}
	}
	m.pumpLocked()
	m.mu.Unlock()

	return ids, nil
}

// Get returns a point-in-time snapshot of jobID from memory or persisted disk history.
func (m *Manager) Get(jobID string) (*JobSnapshot, error) {
	validID, err := ValidateJobID(jobID)
	if err != nil {
		return nil, err
	}

	m.mu.Lock()
	if _, sub := m.submitting[validID]; sub {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusConflict, Code: "job_submitting", Message: "Job submission is still in progress."}
	}
	if _, rem := m.removing[validID]; rem {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusNotFound, Code: "unknown_job", Message: fmt.Sprintf("No job %q.", jobID)}
	}
	if mj, ok := m.jobs[validID]; ok {
		snap := m.snapshotLocked(mj)
		m.mu.Unlock()
		return snap, nil
	}
	m.mu.Unlock()

	rec, err := m.history.Get(validID)
	if err != nil {
		return nil, err
	}
	if rec == nil || !rec.Done() {
		return nil, &RequestError{Status: http.StatusNotFound, Code: "unknown_job", Message: fmt.Sprintf("No job %q.", jobID)}
	}
	return NewJobSnapshot(rec, nil), nil
}

// Wait blocks until jobID finishes, timeout elapses, or ctx is cancelled, returning the latest snapshot.
func (m *Manager) Wait(ctx context.Context, jobID string, timeout time.Duration) (*JobSnapshot, error) {
	validID, err := ValidateJobID(jobID)
	if err != nil {
		return nil, err
	}

	m.mu.Lock()
	mj, ok := m.jobs[validID]
	var doneCh chan struct{}
	if ok {
		doneCh = mj.doneCh
	}
	m.mu.Unlock()

	if !ok {
		return m.Get(validID)
	}
	select {
	case <-doneCh:
		return m.Get(validID)
	default:
	}

	if timeout <= 0 {
		return m.Get(validID)
	}
	timer := time.NewTimer(timeout)
	defer timer.Stop()

	select {
	case <-doneCh:
	case <-timer.C:
	case <-ctx.Done():
		return nil, ctx.Err()
	}
	return m.Get(validID)
}

// Summaries merges live and persisted job summaries filtered by optional status.
func (m *Manager) Summaries(status string) []JobSummary {
	m.mu.Lock()
	live := make([]JobSummary, 0, len(m.jobs))
	for _, mj := range m.jobs {
		live = append(live, mj.rec.Summary())
	}
	m.mu.Unlock()

	var saved []JobSummary
	if status == "" || Status(status).IsFinished() {
		saved = m.history.Summaries(status)
	}
	return MergeSummaries(live, saved, status)
}

// Details merges live and persisted job details filtered by optional status.
func (m *Manager) Details(status string, includeInputs bool) []JobDetail {
	page, _ := m.DetailsPage(status, includeInputs, 0, 0)
	return page
}

// RemoteDetails merges live and persisted strictly allowlisted remote job details filtered by optional status.
func (m *Manager) RemoteDetails(status string) []JobDetail {
	page, _ := m.RemoteDetailsPage(status, 0, 0)
	return page
}

// DetailsPage returns ordered local details, without cloning saved details outside the page.
// The offset and limit must be nonnegative; a zero limit returns all remaining jobs.
func (m *Manager) DetailsPage(status string, includeInputs bool, offset, limit int) ([]JobDetail, bool) {
	view := localDetails
	if includeInputs {
		view = fullDetails
	}
	return m.detailsPage(status, view, offset, limit)
}

// RemoteDetailsPage is the strictly allowlisted remote equivalent of DetailsPage.
func (m *Manager) RemoteDetailsPage(status string, offset, limit int) ([]JobDetail, bool) {
	return m.detailsPage(status, remoteDetails, offset, limit)
}

func (m *Manager) detailsPage(status string, view detailView, offset, limit int) ([]JobDetail, bool) {
	m.mu.Lock()
	queueInfo := m.describeQueueLocked()
	live := make([]JobDetail, 0, len(m.jobs))
	for _, mj := range m.jobs {
		queue := queueInfo[mj.rec.ID]
		if view == remoteDetails {
			live = append(live, mj.rec.RemoteDetail(queue))
		} else {
			live = append(live, mj.rec.Detail(queue, view == fullDetails))
		}
	}
	m.mu.Unlock()

	var saved []*JobDetail
	if status == "" || Status(status).IsFinished() {
		saved = m.history.detailSnapshots(status, view)
	}
	return mergeDetailPage(live, saved, status, offset, limit)
}

// SubscribeJob subscribes to SSE events for jobID after afterSeq (Last-Event-ID).
// Registers live jobs atomically while holding m.mu (preserving m.mu -> hub.mu lock order).
func (m *Manager) SubscribeJob(jobID string, afterSeq int64) (*JobSubscription, error) {
	validID, err := ValidateJobID(jobID)
	if err != nil {
		return nil, err
	}

	m.mu.Lock()
	if _, sub := m.submitting[validID]; sub {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusConflict, Code: "job_submitting", Message: "Job submission is still in progress."}
	}
	if _, rem := m.removing[validID]; rem {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusNotFound, Code: "unknown_job", Message: fmt.Sprintf("No job %q.", jobID)}
	}
	if mj, ok := m.jobs[validID]; ok {
		rec := mj.rec
		ts := rec.Created
		if rec.Finished != nil && *rec.Finished != "" {
			ts = *rec.Finished
		} else if rec.Started != nil && *rec.Started != "" {
			ts = *rec.Started
		}
		current := &JobEvent{
			Type:   "status",
			Time:   ts,
			Status: rec.Status,
		}
		sub := m.hub.SubscribeJob(rec.ID, afterSeq, current)
		m.mu.Unlock()
		return sub, nil
	}
	m.mu.Unlock()

	rec, err := m.history.Get(validID)
	if err != nil {
		return nil, err
	}
	if rec == nil || !rec.Done() {
		return nil, &RequestError{Status: http.StatusNotFound, Code: "unknown_job", Message: fmt.Sprintf("No job %q.", jobID)}
	}
	ts := rec.Created
	if rec.Finished != nil && *rec.Finished != "" {
		ts = *rec.Finished
	}
	current := &JobEvent{
		Type:   "status",
		Time:   ts,
		Status: rec.Status,
	}
	return m.hub.SubscribeJob(rec.ID, afterSeq, current), nil
}

// SubscribeGlobal subscribes to global job updates, optionally replaying current in-memory jobs.
// Holds m.mu across snapshotting and hub registration so no transition can be missed in between.
func (m *Manager) SubscribeGlobal(replayCurrent bool) *GlobalSubscription {
	m.mu.Lock()
	defer m.mu.Unlock()

	var replay []GlobalJobEvent
	if replayCurrent {
		replay = make([]GlobalJobEvent, 0, len(m.jobs))
		for _, mj := range m.jobs {
			rec := mj.rec
			ts := rec.Created
			if rec.Finished != nil && *rec.Finished != "" {
				ts = *rec.Finished
			} else if rec.Started != nil && *rec.Started != "" {
				ts = *rec.Started
			}
			replay = append(replay, GlobalJobEvent{
				JobID:    rec.ID,
				Op:       rec.Op,
				Type:     "status",
				Time:     ts,
				Status:   rec.Status,
				Progress: rec.Progress.Clone(),
				Error:    rec.Error.Clone(),
			})
		}
	}
	return m.hub.SubscribeGlobal(replay)
}

// Cancel cancels a queued job immediately or signals a running worker to stop cleanly
// (escalating to process-group termination after CancelGrace).
func (m *Manager) Cancel(jobID string, strict bool) (*JobSnapshot, error) {
	validID, err := ValidateJobID(jobID)
	if err != nil {
		return nil, err
	}

	var (
		persistRec *JobRecord
		stopTarget *activeWorker
	)

	m.mu.Lock()
	if _, submitting := m.submitting[validID]; submitting {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusConflict, Code: "job_submitting", Message: "Job submission is still in progress."}
	}
	mj, ok := m.jobs[validID]
	if !ok {
		m.mu.Unlock()
		// Check persisted disk history for finished jobs in strict mode.
		rec, rerr := m.history.Get(validID)
		if rerr != nil {
			return nil, rerr
		}
		if rec == nil {
			if strict {
				return nil, &RequestError{Status: http.StatusNotFound, Code: "unknown_job", Message: fmt.Sprintf("No job %q.", jobID)}
			}
			return nil, nil
		}
		if !rec.Done() {
			return nil, &RequestError{Status: http.StatusConflict, Code: "job_submitting", Message: "Job submission is still in progress."}
		}
		if strict {
			return nil, &RequestError{Status: http.StatusConflict, Code: "finished", Message: fmt.Sprintf("Job %s already finished (%s).", rec.ID, rec.Status)}
		}
		return NewJobSnapshot(rec, nil), nil
	}

	if mj.rec.Done() {
		snap := m.snapshotLocked(mj)
		m.mu.Unlock()
		if strict {
			return nil, &RequestError{Status: http.StatusConflict, Code: "finished", Message: fmt.Sprintf("Job %s already finished (%s).", mj.rec.ID, mj.rec.Status)}
		}
		return snap, nil
	}

	if idx := indexOfString(m.queue, validID); idx >= 0 {
		m.queue = append(m.queue[:idx], m.queue[idx+1:]...)
		m.finishLocked(mj, StatusCancelled, &JobError{
			Kind:    "cancelled",
			Message: "Cancelled before it started.",
		})
		persistRec = mj.rec.Clone()
		snap := m.snapshotLocked(mj)
		m.pumpLocked()
		m.wg.Add(1)
		m.mu.Unlock()

		defer m.wg.Done()
		m.persistFinished(persistRec)
		mj.releaseLeases()
		mj.markDone()
		return snap, nil
	}

	var stopWorker WorkerProcess
	if _, already := m.cancelling[validID]; !already {
		m.cancelling[validID] = struct{}{}
		ts := JobTimestamp(m.now())
		mj.rec.CancelRequested = &ts
		m.publishLocked(mj.rec, JobEvent{
			Type:   "status",
			Time:   ts,
			Status: StatusCancelling,
		}, nil)
		if aw := m.active[validID]; aw != nil {
			close(aw.cancelCh)
			if aw.worker != nil {
				stopTarget = aw
				stopWorker = aw.worker
			}
		}
	}
	snap := m.snapshotLocked(mj)
	if stopTarget != nil {
		m.wg.Add(1)
	}
	m.mu.Unlock()

	if stopTarget != nil {
		go func(id string, aw *activeWorker, w WorkerProcess) {
			defer m.wg.Done()
			m.stopWorkerProcess(context.Background(), id, aw, w, m.opts.CancelGrace)
		}(validID, stopTarget, stopWorker)
	}
	return snap, nil
}

// LogPath validates jobID and returns its <jobsDir>/<id>.log path.
func (m *Manager) LogPath(jobID string) (string, error) {
	validID, err := ValidateJobID(jobID)
	if err != nil {
		return "", err
	}
	if _, err := m.Get(validID); err != nil {
		return "", err
	}
	return filepath.Join(m.jobsDir, validID+".log"), nil
}

// OpenLogFile validates jobID, verifies the job exists, and opens its regular log file
// confined inside the jobs directory (returns nil, nil, nil if no log file exists yet).
func (m *Manager) OpenLogFile(jobID string) (*os.File, os.FileInfo, error) {
	validID, err := ValidateJobID(jobID)
	if err != nil {
		return nil, nil, err
	}
	if _, err := m.Get(validID); err != nil {
		return nil, nil, err
	}
	return OpenJobLogInRoot(m.history.Root(), validID+".log")
}

// StreamLog streams a bounded UTF-8 normalized snapshot of jobID's log directly to dst
// in fixed 64 KiB chunks without buffering the selected range in memory.
func (m *Manager) StreamLog(jobID string, tail int, maxBytes int64, onHeader func(truncated bool), dst io.Writer) error {
	return m.StreamLogWithSize(jobID, tail, maxBytes, func(truncated bool, _ int64) {
		if onHeader != nil {
			onHeader(truncated)
		}
	}, dst)
}

// StreamLogWithSize streams a bounded UTF-8 normalized snapshot of jobID's log and passes the
// exact end byte offset read from the file to onHeader.
func (m *Manager) StreamLogWithSize(jobID string, tail int, maxBytes int64, onHeader func(truncated bool, size int64), dst io.Writer) error {
	validID, err := ValidateJobID(jobID)
	if err != nil {
		return err
	}
	if _, err := m.Get(validID); err != nil {
		return err
	}
	return StreamJobLogInRootWithSize(m.history.Root(), validID+".log", tail, maxBytes, onHeader, dst)
}

// StreamLogPreview streams an incremental-safe bounded tail preview of jobID's log and passes
// byte boundaries and file generation identity to onHeader.
func (m *Manager) StreamLogPreview(jobID string, tail int, maxBytes int64, onHeader func(LogStreamMeta), dst io.Writer) error {
	validID, err := ValidateJobID(jobID)
	if err != nil {
		return err
	}
	rec, err := m.Get(validID)
	if err != nil {
		return err
	}
	return StreamJobLogPreviewInRoot(m.history.Root(), validID+".log", tail, maxBytes, !rec.Done(), onHeader, dst)
}

// StreamLogRange streams incremental normalized UTF-8 log bytes starting at byte offset `from`,
// resetting to a fresh bounded tail snapshot whenever sinceGeneration no longer matches the file.
func (m *Manager) StreamLogRange(
	jobID string,
	from int64,
	tail int,
	maxBytes int64,
	sinceGeneration string,
	onHeader func(LogStreamMeta),
	dst io.Writer,
) error {
	validID, err := ValidateJobID(jobID)
	if err != nil {
		return err
	}
	rec, err := m.Get(validID)
	if err != nil {
		return err
	}
	return StreamJobLogRangeInRoot(m.history.Root(), validID+".log", from, tail, maxBytes, !rec.Done(), sinceGeneration, onHeader, dst)
}

// ReadLog returns a bounded UTF-8 snapshot of jobID's log file.
func (m *Manager) ReadLog(jobID string, tail int, maxBytes int64) ([]byte, bool, error) {
	var buf bytes.Buffer
	var truncated bool
	err := m.StreamLog(jobID, tail, maxBytes, func(t bool) {
		truncated = t
	}, &buf)
	if err != nil {
		return nil, false, err
	}
	if buf.Len() == 0 {
		return nil, truncated, nil
	}
	return buf.Bytes(), truncated, nil
}

// RemoveHistory deletes finished job records and logs from memory and disk without touching output files.
// Coordinates with in-flight terminal saves and Close so removed records can never be resurrected
// and Close never releases ownership before removal finishes.
func (m *Manager) RemoveHistory(jobIDs []string, allFinished bool, strict bool) ([]string, error) {
	var requested []string
	if !allFinished {
		if len(jobIDs) == 0 || len(jobIDs) > MaxHistoryRemoveIDs {
			return nil, &RequestError{
				Status:  http.StatusBadRequest,
				Code:    "usage",
				Message: fmt.Sprintf("Expected between 1 and %d job IDs.", MaxHistoryRemoveIDs),
			}
		}
		seen := make(map[string]struct{}, len(jobIDs))
		for _, raw := range jobIDs {
			id, err := ValidateJobID(raw)
			if err != nil {
				return nil, err
			}
			if _, dup := seen[id]; dup {
				continue
			}
			seen[id] = struct{}{}
			requested = append(requested, id)
		}
	}

	var savedIDs []string
	if allFinished {
		savedIDs = m.history.FinishedIDs()
	}

	m.mu.Lock()
	if m.closing {
		m.mu.Unlock()
		return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "stopping", Message: "The server is stopping."}
	}
	m.wg.Add(1)
	defer m.wg.Done()

	var targets []string
	if allFinished {
		seen := make(map[string]struct{}, len(savedIDs)+len(m.jobs))
		for _, id := range savedIDs {
			if !m.isActiveLocked(id) && !m.isRemovingOrUnsavedBusyLocked(id) {
				seen[id] = struct{}{}
				targets = append(targets, id)
			}
		}
		for id, mj := range m.jobs {
			if mj.rec.Done() && !m.isActiveLocked(id) && !m.isRemovingOrUnsavedBusyLocked(id) {
				if _, dup := seen[id]; !dup {
					seen[id] = struct{}{}
					targets = append(targets, id)
				}
			}
		}
	} else {
		targets = requested
	}

	if len(targets) == 0 {
		m.mu.Unlock()
		return []string{}, nil
	}

	// Wait briefly if any target has a terminal save currently in flight so removal cannot race
	// with persistFinished and later resurrect the record/log.
	if !allFinished {
		var timedOut bool
		timer := time.AfterFunc(removeBusyTimeout, func() {
			m.mu.Lock()
			timedOut = true
			m.cond.Broadcast()
			m.mu.Unlock()
		})
		for !m.closing && !timedOut {
			retryID := ""
			busy := false
			for _, id := range targets {
				if m.isActiveLocked(id) {
					timer.Stop()
					m.mu.Unlock()
					return nil, &RequestError{
						Status:  http.StatusConflict,
						Code:    "job_active",
						Message: fmt.Sprintf("Active job %s cannot be removed from history; cancel it first.", id),
					}
				}
				if _, rem := m.removing[id]; rem {
					busy = true
					break
				}
				if _, fin := m.finishing[id]; fin {
					busy = true
					break
				}
				if _, sav := m.saving[id]; sav {
					busy = true
					break
				}
				if _, uns := m.unsaved[id]; uns {
					retryID = id
					break
				}
			}
			if retryID != "" {
				// Retry once synchronously if a previous terminal save had failed.
				rec := m.unsaved[retryID].Clone()
				m.saving[retryID] = struct{}{}
				m.mu.Unlock()
				saveErr := m.saveOneRecord(rec)
				m.mu.Lock()
				delete(m.saving, retryID)
				if saveErr == nil {
					m.deleteUnsavedLocked(retryID)
					m.cond.Broadcast()
					continue
				}
				timer.Stop()
				m.mu.Unlock()
				return nil, &RequestError{
					Status:  http.StatusConflict,
					Code:    "job_busy",
					Message: "Job record is temporarily busy; try again.",
				}
			}
			if !busy {
				break
			}
			m.cond.Wait()
		}
		timer.Stop()

		if m.closing {
			m.mu.Unlock()
			return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "stopping", Message: "The server is stopping."}
		}
		for _, id := range targets {
			if m.isActiveLocked(id) {
				m.mu.Unlock()
				return nil, &RequestError{
					Status:  http.StatusConflict,
					Code:    "job_active",
					Message: fmt.Sprintf("Active job %s cannot be removed from history; cancel it first.", id),
				}
			}
			if m.isRemovingOrUnsavedBusyLocked(id) {
				m.mu.Unlock()
				return nil, &RequestError{
					Status:  http.StatusConflict,
					Code:    "job_busy",
					Message: "Job record is temporarily busy; try again.",
				}
			}
		}
	}

	for _, id := range targets {
		m.removing[id] = struct{}{}
	}
	inMemory := make(map[string]struct{})
	for _, id := range targets {
		if _, exists := m.jobs[id]; exists {
			inMemory[id] = struct{}{}
			delete(m.jobs, id)
		}
		if idx := indexOfString(m.finished, id); idx >= 0 {
			m.finished = append(m.finished[:idx], m.finished[idx+1:]...)
		}
	}
	m.mu.Unlock()

	defer func() {
		m.mu.Lock()
		for _, id := range targets {
			delete(m.removing, id)
		}
		m.cond.Broadcast()
		m.mu.Unlock()
	}()

	diskRemoved, err := m.history.Remove(targets)
	if err != nil {
		return nil, err
	}
	if m.onAfterHistoryRemove != nil {
		m.onAfterHistoryRemove()
	}
	removedSet := make(map[string]struct{}, len(diskRemoved)+len(inMemory))
	for _, id := range diskRemoved {
		removedSet[id] = struct{}{}
	}
	for id := range inMemory {
		removedSet[id] = struct{}{}
	}
	removed := make([]string, 0, len(targets))
	for _, id := range targets {
		if _, ok := removedSet[id]; ok {
			removed = append(removed, id)
			m.hub.ForgetJob(id)
			m.hub.PublishRemoved(id)
		}
	}
	if strict && len(removed) == 0 {
		return nil, &RequestError{Status: http.StatusNotFound, Code: "unknown_job", Message: fmt.Sprintf("No job %q.", targets[0])}
	}
	if len(removed) > 0 {
		m.finishedGen.Add(1)
	}
	return removed, nil
}

// Close gracefully shuts down the JobManager: stops admitting new jobs or removals,
// interrupts queued jobs, requests clean stop then process-tree termination on running workers,
// waits for every admitted mutator and rollback to finish, flushes durable records,
// closes all SSE subscribers and store handles, and finally releases owner.guard.
func (m *Manager) Close(ctx context.Context) error {
	if ctx == nil {
		ctx = context.Background()
	}
	m.closeOnce.Do(func() {
		var (
			queuedPersist []*JobRecord
			queuedJobs    []*managedJob
			activeStops   []struct {
				id string
				aw *activeWorker
				w  WorkerProcess
			}
		)

		m.mu.Lock()
		m.closing = true
		m.spawnCancel()
		m.cond.Broadcast()
		code := "server_stopped"
		for _, id := range m.queue {
			if mj, ok := m.jobs[id]; ok && !mj.rec.Done() {
				m.finishLocked(mj, StatusInterrupted, &JobError{
					Kind:    "cancelled",
					Code:    &code,
					Message: ServerStoppedMessage,
				})
				queuedPersist = append(queuedPersist, mj.rec.Clone())
				queuedJobs = append(queuedJobs, mj)
			}
		}
		m.queue = nil

		for id, aw := range m.active {
			mj := m.jobs[id]
			if _, already := m.cancelling[id]; !already {
				m.cancelling[id] = struct{}{}
				if mj != nil && !mj.rec.Done() {
					ts := JobTimestamp(m.now())
					mj.rec.CancelRequested = &ts
					m.publishLocked(mj.rec, JobEvent{
						Type:   "status",
						Time:   ts,
						Status: StatusCancelling,
					}, nil)
				}
			}
			if aw != nil && aw.worker != nil {
				activeStops = append(activeStops, struct {
					id string
					aw *activeWorker
					w  WorkerProcess
				}{id: id, aw: aw, w: aw.worker})
			}
		}
		m.mu.Unlock()

		for i, rec := range queuedPersist {
			m.persistFinished(rec)
			queuedJobs[i].releaseLeases()
			queuedJobs[i].markDone()
		}

		grace := m.opts.CancelGrace
		if deadline, ok := ctx.Deadline(); ok {
			if rem := time.Until(deadline); rem < grace {
				if rem < 0 {
					rem = 0
				}
				grace = rem
			}
		}

		for _, item := range activeStops {
			m.wg.Add(1)
			go func(id string, aw *activeWorker, w WorkerProcess) {
				defer m.wg.Done()
				m.stopWorkerProcess(ctx, id, aw, w, grace)
			}(item.id, item.aw, item.w)
		}

		waitDone := make(chan struct{})
		go func() {
			m.wg.Wait()
			close(waitDone)
		}()

		select {
		case <-waitDone:
		case <-ctx.Done():
			m.closeErr = ctx.Err()
			// Force-terminate any stubborn remaining workers and wait for all mutators/reapers to unwind
			// before releasing owner.guard.
			m.mu.Lock()
			var stubborn []WorkerProcess
			for _, aw := range m.active {
				if aw != nil && aw.worker != nil {
					stubborn = append(stubborn, aw.worker)
				}
			}
			m.mu.Unlock()
			killCtx, killCancel := context.WithTimeout(context.Background(), m.opts.KillGrace+time.Second)
			for _, w := range stubborn {
				_ = w.Terminate(killCtx, 0)
			}
			killCancel()
			<-waitDone
		}

		if err := m.persistFinished(nil); err != nil {
			m.closeErr = errors.Join(m.closeErr, err)
		}
		m.mu.Lock()
		for _, mj := range m.jobs {
			mj.releaseLeases()
			mj.markDone()
		}
		m.mu.Unlock()

		m.hub.Close()
		_ = m.history.Close()
		m.ownerLock.Release()
	})
	return m.closeErr
}

// Internals ------------------------------------------------------------------

func (m *Manager) isActiveLocked(jobID string) bool {
	if _, ok := m.submitting[jobID]; ok {
		return true
	}
	if _, ok := m.active[jobID]; ok {
		return true
	}
	if indexOfString(m.queue, jobID) >= 0 {
		return true
	}
	if mj, ok := m.jobs[jobID]; ok && !mj.rec.Done() {
		return true
	}
	return false
}

func (m *Manager) isRemovingOrUnsavedBusyLocked(jobID string) bool {
	if _, ok := m.removing[jobID]; ok {
		return true
	}
	if _, ok := m.finishing[jobID]; ok {
		return true
	}
	if _, ok := m.saving[jobID]; ok {
		return true
	}
	if _, ok := m.unsaved[jobID]; ok {
		return true
	}
	return false
}

func (m *Manager) snapshotLocked(mj *managedJob) *JobSnapshot {
	var q *JobQueue
	if mj.rec.Status == StatusQueued {
		q = m.describeQueueLocked()[mj.rec.ID]
	}
	return NewJobSnapshot(mj.rec, q)
}

func (m *Manager) describeQueueLocked() map[string]*JobQueue {
	var analysisActive, downloadActive []*managedJob
	var allActive []*managedJob
	for id := range m.active {
		mj, ok := m.jobs[id]
		if !ok || mj.rec.Kind == KindQuery {
			continue
		}
		allActive = append(allActive, mj)
		if mj.rec.IsDownload() {
			downloadActive = append(downloadActive, mj)
		} else {
			analysisActive = append(analysisActive, mj)
		}
	}

	var analysisPos, downloadPos int
	waiting := make(map[string]*JobQueue, len(m.queue))
	for _, id := range m.queue {
		mj, ok := m.jobs[id]
		if !ok {
			continue
		}
		isDL := mj.rec.IsDownload()
		var pos int
		if isDL {
			downloadPos++
			pos = downloadPos
		} else {
			analysisPos++
			pos = analysisPos
		}
		if m.closing {
			waiting[id] = &JobQueue{Position: pos, Reason: "stopping"}
			continue
		}
		blocker := ""
		for _, other := range allActive {
			if foldersOverlap(mj.writeFolders, other.writeFolders) {
				blocker = other.rec.ID
				break
			}
		}
		if blocker != "" {
			waiting[id] = &JobQueue{
				Position:    pos,
				Reason:      "output_folder",
				BlockingJob: blocker,
			}
			continue
		}
		peers := analysisActive
		limit := m.opts.MaxJobs
		reason := "analysis_slot"
		if isDL {
			peers = downloadActive
			limit = m.opts.MaxDownloads
			reason = "download_slot"
		}
		if len(peers) >= limit {
			q := &JobQueue{Position: pos, Reason: reason}
			if len(peers) == 1 {
				q.BlockingJob = peers[0].rec.ID
			}
			waiting[id] = q
		}
	}
	return waiting
}

func (m *Manager) pumpLocked() {
	if m.closing {
		return
	}
	var analysisCount, downloadCount int
	var busyFolders []string
	for id := range m.active {
		mj, ok := m.jobs[id]
		if !ok || mj.rec.Kind == KindQuery {
			continue
		}
		if mj.rec.IsDownload() {
			downloadCount++
		} else {
			analysisCount++
		}
		busyFolders = append(busyFolders, mj.writeFolders...)
	}

	remaining := m.queue[:0]
	for _, id := range m.queue {
		mj, ok := m.jobs[id]
		if !ok {
			continue
		}
		isDL := mj.rec.IsDownload()
		slotFull := (isDL && downloadCount >= m.opts.MaxDownloads) ||
			(!isDL && analysisCount >= m.opts.MaxJobs)
		if slotFull || foldersOverlap(mj.writeFolders, busyFolders) {
			remaining = append(remaining, id)
			continue
		}
		m.startLocked(mj)
		if isDL {
			downloadCount++
		} else {
			analysisCount++
		}
		busyFolders = append(busyFolders, mj.writeFolders...)
	}
	m.queue = remaining
}

func (m *Manager) startLocked(mj *managedJob) {
	now := m.now()
	ts := JobTimestamp(now)
	mj.rec.Status = StatusRunning
	mj.rec.Started = &ts
	mj.rec.StartedNs = now.UnixNano()
	aw := newActiveWorker()
	m.active[mj.rec.ID] = aw
	m.publishLocked(mj.rec, JobEvent{
		Type:   "status",
		Time:   ts,
		Status: StatusRunning,
	}, nil)

	req := m.buildWorkerRequest(mj)

	m.wg.Add(1)
	go func() {
		defer m.wg.Done()
		m.launchWorker(mj, aw, req)
	}()
}

func (m *Manager) buildWorkerRequest(mj *managedJob) WorkerRequest {
	var cfgPtr *string
	var wsDirPtr *string
	if m.opts.ConfigPath != "" {
		c := m.opts.ConfigPath
		cfgPtr = &c
	} else if m.opts.WorkspaceDir != "" {
		w := m.opts.WorkspaceDir
		wsDirPtr = &w
	}
	// Preserve nil (unrestricted) versus non-nil empty []string{} (deny-all read scope in worker.py).
	allowed := m.Allowed()
	var card *bool
	if m.opts.Card != nil && !*m.opts.Card {
		f := false
		card = &f
	} else if mj.rec.Card != nil {
		card = cloneBoolPtr(mj.rec.Card)
	} else {
		card = cloneBoolPtr(m.opts.Card)
	}

	overrides := cloneMap(m.opts.WorkingCopyOverrides)
	if overrides == nil {
		overrides = map[string]any{}
	}
	approvedOnline := make([]string, len(mj.approvedOnlineOnly))
	copy(approvedOnline, mj.approvedOnlineOnly)

	var wsLeasePtr *string
	if mj.workspaceLease != "" {
		s := mj.workspaceLease
		wsLeasePtr = &s
	}

	return WorkerRequest{
		Op:                   mj.rec.Op,
		WorkspaceLease:       wsLeasePtr,
		Params:               cloneMap(mj.rec.Params),
		ConversionEvidence:   cloneMap(mj.conversionEvidence),
		ApprovedDownloadPlan: cloneStringPtr(mj.approvedDownloadPlan),
		ApprovedOnlineOnly:   approvedOnline,
		Config:               cfgPtr,
		WorkspaceDir:         wsDirPtr,
		WorkingCopyOverrides: overrides,
		Debug:                m.opts.Debug,
		Allowed:              allowed,
		LogInvocation:        mj.rec.Origin != nil,
		Card:                 card,
	}
}

type workerReapResult struct {
	exitCode   int
	signalName string
	err        error
}

func (m *Manager) terminateWorkerBounded(w WorkerProcess, grace time.Duration) {
	if w == nil {
		return
	}
	killCtx, killCancel := context.WithTimeout(context.Background(), grace+2*time.Second)
	defer killCancel()
	_ = w.Terminate(killCtx, grace)
}

// workerStartRecord captures configuration after queue admission and before spawn.
// The generation detects resolver rebinds, not edits between capture and the
// worker's own configuration read. Only the worker can report what it loaded.
func (m *Manager) workerStartRecord(mj *managedJob, aw *activeWorker) *JobRecord {
	jobID := mj.rec.ID
	aborted := func() bool {
		return m.closing || m.isCancellingLocked(jobID) || m.active[jobID] != aw
	}
	var fingerprints ConfigFingerprints
	m.mu.Lock()
	for m.configFingerprint != nil && !aborted() {
		capture, generation := m.configFingerprint, m.configFingerprintGen
		m.mu.Unlock()
		// A filesystem read may not be interruptible. Let it finish independently
		// without holding up shutdown or keeping a cancelled job's slot.
		result := make(chan ConfigFingerprints, 1)
		go func() { result <- capture() }()
		select {
		case fingerprints = <-result:
		case <-aw.cancelCh:
			return nil
		case <-m.spawnCtx.Done():
			return nil
		}
		m.mu.Lock()
		if generation == m.configFingerprintGen {
			break
		}
		// A workspace rebind replaced the resolver during capture. Retry with the new paths.
	}
	defer m.mu.Unlock()
	if aborted() {
		return nil
	}
	if m.configFingerprint != nil {
		mj.rec.ConfigFingerprint = fingerprints.Content
		mj.rec.ConfigMetadataFingerprint = fingerprints.Metadata
		mj.rec.ConfigAllLocal = fingerprints.AllLocal
		if mj.rec.ConfigFingerprint == "" {
			// Distinguish a failed capture from a legacy record without metadata.
			mj.rec.ConfigFingerprint = "unavailable"
		}
	}
	return mj.rec.Clone()
}

func (m *Manager) launchWorker(mj *managedJob, aw *activeWorker, req WorkerRequest) {
	jobID := mj.rec.ID

	var (
		logWriter  *BoundedLogWriter
		worker     WorkerProcess
		started    bool
		exitCode   *int
		signalName string
		resultMu   sync.Mutex
		result     map[string]any
		launchErr  error
	)

	defer func() {
		aw.markDone()
		if worker != nil {
			// Best-effort non-blocking close of stdin if not already closed.
			select {
			case <-aw.stdinLock:
				if !aw.stdinGone && worker.Stdin() != nil {
					aw.stdinGone = true
					_ = worker.Stdin().Close()
				}
				aw.stdinLock <- struct{}{}
			default:
			}
			if worker.Stdout() != nil {
				_ = worker.Stdout().Close()
			}
		}
		if logWriter != nil {
			_ = logWriter.Close()
		}
		resultMu.Lock()
		finalResult := result
		resultMu.Unlock()
		m.completeWorker(mj, started, exitCode, signalName, finalResult, launchErr)
	}()

	recSnapshot := m.workerStartRecord(mj, aw)
	if recSnapshot == nil {
		return
	}

	var err error
	logWriter, err = OpenBoundedLogInRoot(m.history.Root(), jobID+".log", m.opts.MaxLogBytes)
	if err != nil {
		launchErr = fmt.Errorf("Could not open the job log: %w", err)
		return
	}
	writeJobLogHeader(logWriter, recSnapshot)

	worker, err = m.spawner.Spawn(m.spawnCtx, WorkerLaunchSpec{
		JobID:   jobID,
		Request: req,
		Stderr:  logWriter,
	})
	if err != nil {
		launchErr = fmt.Errorf("Could not start a worker: %w", err)
		return
	}

	// Start ONE reaper immediately after spawn so the leader is always reaped concurrently
	// and never lingers as a zombie blocking process-group termination.
	reapCh := make(chan workerReapResult, 1)
	go func(w WorkerProcess) {
		code, sig, werr := w.Wait()
		reapCh <- workerReapResult{exitCode: code, signalName: sig, err: werr}
	}(worker)

	// Drain stdout concurrently before writing the request so a worker emitting output
	// before draining a large request cannot deadlock on full pipes.
	stdoutDone := make(chan struct{})
	if worker.Stdout() != nil {
		go func(stdout io.ReadCloser) {
			defer close(stdoutDone)
			_ = ReadWorkerStream(
				stdout,
				m.opts.MaxProtocolLineBytes,
				func(ev WorkerEvent) {
					switch ev.Event {
					case "progress":
						if ev.Progress == nil {
							return
						}
						m.mu.Lock()
						if !ev.Progress.Equal(mj.rec.Progress) {
							mj.rec.Progress = ev.Progress.Clone()
							if ev.Progress.WorkingCopy != nil {
								mj.rec.WorkingCopy = ev.Progress.WorkingCopy.Clone()
							}
							m.publishLocked(mj.rec, ProgressEvent(0, JobTimestamp(m.now()), ev.Progress), nil)
						}
						m.mu.Unlock()
					case "invocation":
						if ev.Invocation != nil {
							m.mu.Lock()
							mj.rec.Invocation = ev.Invocation.Clone()
							m.mu.Unlock()
						}
					case "result":
						resultMu.Lock()
						result = ev.Result
						resultMu.Unlock()
					case "log":
						if ev.LogMessage != "" {
							logWriter.WriteLine(ev.LogMessage)
						}
					}
				},
				func(rawLine string) {
					_, _ = logWriter.Write([]byte(rawLine))
				},
			)
		}(worker.Stdout())
	} else {
		close(stdoutDone)
	}

	drainStdoutBounded := func() {
		timer := time.NewTimer(stdoutDrainGraceAfterExit)
		defer timer.Stop()
		select {
		case <-stdoutDone:
			return
		case <-timer.C:
		}
		if worker.Stdout() != nil {
			_ = worker.Stdout().Close()
		}
		select {
		case <-stdoutDone:
		case <-time.After(250 * time.Millisecond):
		}
	}

	reqLine, err := req.MarshalLine()
	if err != nil {
		launchErr = fmt.Errorf("Could not encode worker request: %w", err)
		m.terminateWorkerBounded(worker, m.opts.KillGrace)
		<-reapCh
		drainStdoutBounded()
		return
	}

	// Publish aw.worker before any pipe I/O so Cancel/Close can always locate and kill it.
	m.mu.Lock()
	aw.worker = worker
	aborted := m.closing || m.isCancellingLocked(jobID)
	m.mu.Unlock()
	if aborted {
		<-aw.stdinLock
		aw.stdinGone = true
		if worker.Stdin() != nil {
			_ = worker.Stdin().Close()
		}
		aw.stdinLock <- struct{}{}
		m.terminateWorkerBounded(worker, m.opts.KillGrace)
		<-reapCh
		drainStdoutBounded()
		return
	}

	// Persist running record before delivering request to the worker.
	_ = saveRecordInRoot(m.history.Root(), recSnapshot)

	<-aw.stdinLock
	if aw.stdinGone || worker.Stdin() == nil {
		aw.stdinLock <- struct{}{}
		if worker.Stdin() == nil {
			launchErr = errors.New("Could not start the job: worker stdin is nil")
		}
		m.terminateWorkerBounded(worker, m.opts.KillGrace)
		rr := <-reapCh
		exitCode = &rr.exitCode
		signalName = rr.signalName
		drainStdoutBounded()
		return
	}
	if _, err := worker.Stdin().Write(reqLine); err != nil {
		aw.stdinLock <- struct{}{}
		launchErr = fmt.Errorf("Could not start the job: %w", err)
		m.terminateWorkerBounded(worker, m.opts.KillGrace)
		rr := <-reapCh
		exitCode = &rr.exitCode
		signalName = rr.signalName
		drainStdoutBounded()
		return
	}
	started = true
	aw.stdinLock <- struct{}{}

	rr := <-reapCh
	exitCode = &rr.exitCode
	signalName = rr.signalName
	drainStdoutBounded()
}

func (m *Manager) stopWorkerProcess(ctx context.Context, _ string, aw *activeWorker, w WorkerProcess, grace time.Duration) {
	aw.stopOnce.Do(func() {
		if w == nil {
			return
		}

		// Start the grace deadline immediately and independently of pipe I/O so a stalled
		// request write or full stdin pipe can never delay cancellation or process-tree kill.
		attemptStop := make(chan struct{})
		go func() {
			select {
			case <-aw.stdinLock:
				defer func() { aw.stdinLock <- struct{}{} }()
			case <-aw.doneCh:
				return
			case <-attemptStop:
				return
			}
			if !aw.stdinGone && w.Stdin() != nil {
				aw.cancelSent = true
				_, _ = w.Stdin().Write([]byte("cancel\n"))
				aw.stdinGone = true
				_ = w.Stdin().Close()
			}
		}()

		if grace > 0 {
			timer := time.NewTimer(grace)
			select {
			case <-aw.doneCh:
				timer.Stop()
				close(attemptStop)
				return
			case <-timer.C:
			case <-ctx.Done():
				timer.Stop()
			}
		} else {
			select {
			case <-aw.doneCh:
				close(attemptStop)
				return
			default:
			}
		}
		close(attemptStop)

		// Worker did not exit within grace: terminate its entire process tree + descendants
		// without ever waiting for the stdin writer goroutine.
		m.terminateWorkerBounded(w, m.opts.KillGrace)
	})
}

func (m *Manager) completeWorker(
	mj *managedJob,
	started bool,
	exitCode *int,
	signalName string,
	result map[string]any,
	launchErr error,
) {
	var logSummary string
	if result == nil && launchErr == nil {
		logSummary = ExtractLogErrorSummaryInRoot(m.history.Root(), mj.rec.ID+".log")
	}

	var persistRec *JobRecord

	m.mu.Lock()
	jobID := mj.rec.ID
	if _, active := m.active[jobID]; !active {
		m.mu.Unlock()
		return
	}

	if !started {
		mj.rec.Started = nil
		mj.rec.StartedNs = 0
	}

	_, cancelled := m.cancelling[jobID]

	if result != nil && launchErr == nil {
		statusStr, _ := result["status"].(string)
		var status Status
		switch statusStr {
		case "ok":
			status = StatusSucceeded
		case "cancelled":
			if m.closing {
				status = StatusInterrupted
			} else {
				status = StatusCancelled
			}
		default:
			status = StatusFailed
		}

		var repair *RepairHint
		if rawRepair, hasRepair := result["job_repair"]; hasRepair {
			delete(result, "job_repair")
			repair = parseRepairHint(rawRepair)
		}
		mj.rec.Result = cloneMap(result)
		switch rawCode := result["exit_code"].(type) {
		case float64:
			c := int(rawCode)
			mj.rec.ExitCode = &c
		case int:
			c := rawCode
			mj.rec.ExitCode = &c
		case int64:
			c := int(rawCode)
			mj.rec.ExitCode = &c
		case json.Number:
			if iv, err := rawCode.Int64(); err == nil {
				c := int(iv)
				mj.rec.ExitCode = &c
			} else {
				mj.rec.ExitCode = cloneIntPtr(exitCode)
			}
		default:
			mj.rec.ExitCode = cloneIntPtr(exitCode)
		}

		workerErr := parseJobError(result["error"])
		if status == StatusInterrupted && m.closing {
			code := "server_stopped"
			if workerErr == nil {
				workerErr = &JobError{}
			}
			workerErr.Kind = "cancelled"
			workerErr.Code = &code
			workerErr.Message = ServerStoppedMessage
		}
		if status == StatusFailed && workerErr != nil && repair != nil {
			workerErr.RepairOp = repair.Op
			workerErr.Repair = repair
		}
		m.finishLocked(mj, status, workerErr)
	} else {
		mj.rec.ExitCode = cloneIntPtr(exitCode)
		switch {
		case m.closing:
			code := "server_stopped"
			m.finishLocked(mj, StatusInterrupted, &JobError{
				Kind:    "cancelled",
				Code:    &code,
				Message: ServerStoppedMessage,
			})
		case cancelled:
			m.finishLocked(mj, StatusCancelled, &JobError{
				Kind:    "cancelled",
				Message: "Stopped on request before writing a result.",
			})
		case launchErr != nil:
			var code *string
			var requestErr *RequestError
			if errors.As(launchErr, &requestErr) {
				code = &requestErr.Code
			}
			m.finishLocked(mj, StatusFailed, &JobError{
				Kind:    "failure",
				Message: launchErr.Error(),
				Code:    code,
			})
		default:
			code := 0
			if exitCode != nil {
				code = *exitCode
			}
			signalled, msg := UnexpectedExitMessage(code, signalName)
			if !signalled && logSummary != "" {
				msg = fmt.Sprintf("%s Last log line: %s", msg, logSummary)
			}
			if signalled {
				m.finishLocked(mj, StatusInterrupted, &JobError{
					Kind:    "cancelled",
					Message: msg,
				})
			} else {
				m.finishLocked(mj, StatusFailed, &JobError{
					Kind:    "failure",
					Message: msg,
				})
			}
		}
	}

	persistRec = mj.rec.Clone()
	delete(m.active, jobID)
	delete(m.cancelling, jobID)
	m.pumpLocked()
	m.mu.Unlock()

	m.persistFinished(persistRec)
	mj.releaseLeases()
	mj.markDone()
}

func (m *Manager) nextSeqLocked() uint64 {
	m.seq++
	return m.seq
}

func (m *Manager) finishLocked(mj *managedJob, status Status, jobErr *JobError) {
	now := m.now()
	ts := JobTimestamp(now)
	mj.rec.Status = status
	mj.rec.Finished = &ts
	mj.rec.FinishedNs = now.UnixNano()
	mj.rec.FinishedSeq = m.nextSeqLocked()
	if status == StatusCancelled {
		c := CancelledExitCode
		mj.rec.ExitCode = &c
	}
	if jobErr != nil {
		mj.rec.Error = jobErr.Clone()
	}
	m.conversions.sealLocked(mj)
	m.conversions.releaseLocked(mj.rec.ID)
	m.finishing[mj.rec.ID] = struct{}{}
	m.setUnsavedLocked(mj.rec.Clone())
	m.publishLocked(mj.rec, JobEvent{
		Type:   "status",
		Time:   ts,
		Status: status,
	}, mj.rec.Error)
	m.finishedGen.Add(1)
	m.cond.Broadcast()
}

func (m *Manager) saveOneRecord(rec *JobRecord) error {
	if rec == nil {
		return nil
	}
	AppendCompletionNotesInRoot(m.history.Root(), rec, m.now(), m.opts.MaxLogBytes)
	return m.history.Save(rec)
}

// Always claim the current pending snapshot, not a caller clone that another
// writer may already have saved and history removal may already have retired.
func (m *Manager) persistFinished(_ *JobRecord) error {
	m.mu.Lock()
	batch := make([]*JobRecord, 0, len(m.unsaved))
	for id, pending := range m.unsaved {
		if _, alreadySaving := m.saving[id]; alreadySaving {
			continue
		}
		m.saving[id] = struct{}{}
		batch = append(batch, pending.Clone())
	}
	m.mu.Unlock()

	anySaved := false
	var saveErrors []error
	for _, item := range batch {
		saveErr := m.saveOneRecord(item)
		if saveErr != nil {
			saveErrors = append(saveErrors, fmt.Errorf("save job %s: %w", item.ID, saveErr))
		}
		m.mu.Lock()
		delete(m.saving, item.ID)
		delete(m.finishing, item.ID)
		if saveErr == nil {
			anySaved = true
			m.deleteUnsavedLocked(item.ID)
			if _, exists := m.jobs[item.ID]; exists {
				if indexOfString(m.finished, item.ID) < 0 {
					m.finished = append(m.finished, item.ID)
				}
				for len(m.finished) > MaxFinishedJobs {
					evictID := m.finished[0]
					m.finished = m.finished[1:]
					if !m.isActiveLocked(evictID) && !m.isRemovingOrUnsavedBusyLocked(evictID) {
						delete(m.jobs, evictID)
						m.hub.ForgetJob(evictID)
					}
				}
			}
		}
		m.cond.Broadcast()
		m.mu.Unlock()
	}

	if anySaved {
		if m.history.Prune(m.canReleaseHistory, m.historyRemoved) > 0 {
			m.finishedGen.Add(1)
		}
	}
	return errors.Join(saveErrors...)
}

func (m *Manager) canReleaseHistory(jobID string, removeRecord bool) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.isActiveLocked(jobID) || m.isRemovingOrUnsavedBusyLocked(jobID) {
		return false
	}
	return true
}

func (m *Manager) historyRemoved(jobID string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if idx := indexOfString(m.finished, jobID); idx >= 0 {
		m.finished = append(m.finished[:idx], m.finished[idx+1:]...)
	}
	delete(m.jobs, jobID)
	m.hub.ForgetJob(jobID)
	m.hub.PublishRemoved(jobID)
}

func (m *Manager) publishLocked(rec *JobRecord, ev JobEvent, errRec *JobError) {
	m.hub.Publish(rec.ID, rec.Op, ev, errRec)
}

func (m *Manager) isCancellingLocked(jobID string) bool {
	_, ok := m.cancelling[jobID]
	return ok
}

// GenerateJobID returns a fresh timestamp-prefixed job identifier.
func (m *Manager) GenerateJobID() (string, error) {
	return m.generateJobID()
}

func (m *Manager) generateJobID() (string, error) {
	var b [3]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	return m.now().UTC().Format("20060102-150405-") + hex.EncodeToString(b[:]), nil
}

func writeJobLogHeader(w *BoundedLogWriter, rec *JobRecord) {
	if w == nil || rec == nil {
		return
	}
	w.WriteLine("Job: " + SanitizeLogLine(rec.ID))
	w.WriteLine("Operation: " + SanitizeLogLine(rec.Op))
	if rec.Origin != nil {
		w.WriteLine("Origin: " + SanitizeLogLine(rec.Origin.Surface))
		if len(rec.Origin.People) > 0 {
			w.WriteLine("Library context: " + SanitizeLogLine(strings.Join(rec.Origin.People, ", ")))
		}
		if inputs := DisplayInputs(rec.Op, rec.Params); inputs != nil {
			for _, p := range inputs.Paths {
				w.WriteLine("Input: " + SanitizeLogLine(p))
			}
		}
	}
}

// unknownWriteFolderSentinel matches Python's frozenset({""}) in job_paths.py:write_folders(),
// ensuring two jobs with unspecified write destinations never overlap concurrently.
const unknownWriteFolderSentinel = ""

var (
	outputFileParamNames = []string{
		"output", "out", "outfile", "out_file", "dest", "destination",
		"target", "report", "html", "tsv", "vcf", "bam", "cram", "fastq", "fasta",
	}
	outputDirParamNames = []string{
		"outdir", "dir", "folder", "directory", "cache_dir", "vep_dir", "tempdir",
	}
	referenceDirParamNames = []string{
		"ref", "reference", "reference_library", "library",
	}
)

func canonicalFolderKey(p string) string {
	trimmed := strings.TrimSpace(p)
	if trimmed == "" {
		return ""
	}
	resolved, err := resolvePathAllowingMissing(trimmed)
	if err != nil {
		resolved = filepath.Clean(trimmed)
	}
	if runtime.GOOS == "windows" {
		resolved = strings.ToLower(resolved)
	}
	return resolved
}

func isExistingLocalDir(p string) bool {
	if p == "" || strings.HasPrefix(strings.ToLower(p), "http://") || strings.HasPrefix(strings.ToLower(p), "https://") {
		return false
	}
	info, err := os.Stat(p)
	return err == nil && info.IsDir()
}

func normalizeWriteFolders(kind Kind, explicit []string, params map[string]any, defaultOutdir string) []string {
	if kind == KindQuery {
		return nil
	}
	seen := make(map[string]struct{})
	var out []string
	add := func(p string) {
		key := canonicalFolderKey(p)
		if key == "" {
			return
		}
		if _, dup := seen[key]; !dup {
			seen[key] = struct{}{}
			out = append(out, key)
		}
	}
	if len(explicit) > 0 {
		for _, f := range explicit {
			add(f)
		}
		if len(out) == 0 {
			return []string{unknownWriteFolderSentinel}
		}
		return out
	}

	hasExplicitOutdir := false
	if params != nil {
		if outdir := strings.TrimSpace(strParam(params, "outdir")); outdir != "" {
			hasExplicitOutdir = true
			add(outdir)
		}
		for _, name := range outputDirParamNames {
			if name == "outdir" {
				continue
			}
			if val := strings.TrimSpace(strParam(params, name)); val != "" {
				add(val)
			}
		}
		for _, name := range outputFileParamNames {
			if val := strings.TrimSpace(strParam(params, name)); val != "" {
				if isExistingLocalDir(val) {
					add(val)
				} else if dir := filepath.Dir(val); dir != "" && dir != "." {
					add(dir)
				}
			}
		}
		for _, name := range referenceDirParamNames {
			if val := strings.TrimSpace(strParam(params, name)); val != "" {
				if isExistingLocalDir(val) {
					add(val)
					add(filepath.Join(val, "genomes"))
				} else if dir := filepath.Dir(val); dir != "" && dir != "." {
					add(dir)
				}
			}
		}
		// Include beside-input folders when outdir is omitted, and any input that is itself a directory,
		// matching job_paths.py:write_folders().
		addInputPath := func(val string) {
			trimmed := strings.TrimSpace(val)
			if trimmed == "" || strings.HasPrefix(strings.ToLower(trimmed), "http://") || strings.HasPrefix(strings.ToLower(trimmed), "https://") {
				return
			}
			if isExistingLocalDir(trimmed) {
				add(trimmed)
			} else if !hasExplicitOutdir {
				if dir := filepath.Dir(trimmed); dir != "" && dir != "." {
					add(dir)
				}
			}
		}
		for _, name := range displayInputFieldNames {
			raw, ok := params[name]
			if !ok || raw == nil {
				continue
			}
			switch v := raw.(type) {
			case string:
				addInputPath(v)
			case []string:
				for _, s := range v {
					addInputPath(s)
				}
			case []any:
				for _, item := range v {
					if s, ok := item.(string); ok {
						addInputPath(s)
					}
				}
			}
		}
	}
	if !hasExplicitOutdir && strings.TrimSpace(defaultOutdir) != "" {
		add(defaultOutdir)
	}
	if len(out) == 0 {
		return []string{unknownWriteFolderSentinel}
	}
	return out
}

func foldersOverlap(left, right []string) bool {
	sep := string(os.PathSeparator)
	for _, a := range left {
		for _, b := range right {
			if a == b {
				return true
			}
			if a == "" || b == "" {
				continue
			}
			aPrefix := strings.TrimRight(a, sep) + sep
			bPrefix := strings.TrimRight(b, sep) + sep
			if strings.HasPrefix(a, bPrefix) || strings.HasPrefix(b, aPrefix) {
				return true
			}
		}
	}
	return false
}

func parseJobError(raw any) *JobError {
	m, ok := raw.(map[string]any)
	if !ok || len(m) == 0 {
		return nil
	}
	je := &JobError{
		Kind:     strParam(m, "kind"),
		Message:  strParam(m, "message"),
		RepairOp: strParam(m, "repair_op"),
	}
	if c, ok := m["code"].(string); ok && c != "" {
		je.Code = &c
	}
	if r, ok := m["repair"]; ok {
		je.Repair = parseRepairHint(r)
	}
	return je
}

func parseRepairHint(raw any) *RepairHint {
	m, ok := raw.(map[string]any)
	if !ok || len(m) == 0 {
		return nil
	}
	op := strParam(m, "op")
	if op == "" {
		return nil
	}
	h := &RepairHint{
		Op:              op,
		Path:            strParam(m, "path"),
		RequiresConsent: boolParam(m, "requires_consent"),
	}
	if p, ok := m["params"].(map[string]any); ok {
		h.Params = cloneMap(p)
	}
	return h
}

func indexOfString(slice []string, target string) int {
	for i, s := range slice {
		if s == target {
			return i
		}
	}
	return -1
}
