package jobs

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"
)

const (
	// MaxFinishedJobs matches MAX_FINISHED_JOBS in src/wgsextract_cli/server/jobs.py.
	MaxFinishedJobs = 128
	// DefaultCancelGrace matches CANCEL_GRACE_SECONDS in src/wgsextract_cli/server/jobs.py.
	DefaultCancelGrace = 30 * time.Second
	// DefaultKillGrace bounds SIGTERM -> SIGKILL escalation during process-tree termination.
	DefaultKillGrace = 3 * time.Second
)

// ManagerOptions configures a native Go JobManager.
type ManagerOptions struct {
	// StateDir is the base daemon state directory; jobs are stored in <StateDir>/jobs/.
	StateDir string
	// JobsDir directly specifies the jobs storage directory (takes precedence over StateDir).
	JobsDir string
	// ConfigPath is passed to worker.py as "config".
	ConfigPath string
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
	ApprovedDownloadPlan *string
	ApprovedOnlineOnly   []string
	ConversionEvidence   map[string]any
	Origin               *JobOrigin
	WorkspaceLease       string
}

type managedJob struct {
	rec                  *JobRecord
	writeFolders         []string
	approvedDownloadPlan *string
	approvedOnlineOnly   []string
	conversionEvidence   map[string]any
	workspaceLease       string
	doneCh               chan struct{}
	doneOnce             sync.Once
}

func (mj *managedJob) markDone() {
	mj.doneOnce.Do(func() {
		close(mj.doneCh)
	})
}

type activeWorker struct {
	stdinMu    sync.Mutex
	worker     WorkerProcess
	stdinGone  bool
	doneCh     chan struct{}
	doneOnce   sync.Once
	stopOnce   sync.Once
	cancelSent bool
}

func (aw *activeWorker) markDone() {
	aw.doneOnce.Do(func() {
		close(aw.doneCh)
	})
}

// Manager schedules, runs, tracks, persists, and cancels jobs with native Go concurrency
// and real-time SSE fan-out via EventHub.
type Manager struct {
	opts      ManagerOptions
	jobsDir   string
	now       func() time.Time
	spawner   WorkerSpawner
	ownerLock *ownerLock
	history   *HistoryStore
	hub       *EventHub

	mu         sync.Mutex
	closing    bool
	jobs       map[string]*managedJob
	queue      []string
	active     map[string]*activeWorker
	cancelling map[string]struct{}
	submitting map[string]struct{}
	removing   map[string]struct{}
	finished   []string

	wg        sync.WaitGroup
	closeOnce sync.Once
}

// NewManager creates a JobManager, claims exclusive ownership of <stateDir>/jobs/,
// recovers any orphaned queued/running records cleanly as failed, and initializes the EventHub.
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

	lock, err := acquireOwnerLock(jobsDir)
	if err != nil {
		return nil, err
	}

	history, err := NewHistoryStore(jobsDir, opts.HistoryPolicy, opts.Now)
	if err != nil {
		lock.Release()
		return nil, err
	}

	hub := NewEventHub(EventHubOptions{
		MaxHistoryPerJob: MaxJobEvents,
		SubscriberBuffer: opts.SubscriberBuffer,
	})

	m := &Manager{
		opts:       opts,
		jobsDir:    jobsDir,
		now:        opts.Now,
		spawner:    opts.Spawner,
		ownerLock:  lock,
		history:    history,
		hub:        hub,
		jobs:       make(map[string]*managedJob),
		active:     make(map[string]*activeWorker),
		cancelling: make(map[string]struct{}),
		submitting: make(map[string]struct{}),
		removing:   make(map[string]struct{}),
	}
	// Run an initial retention pass on startup just like jobs.py.
	m.history.Prune(m.canReleaseHistory)
	return m, nil
}

// JobsDir returns the directory storing durable job records and logs.
func (m *Manager) JobsDir() string { return m.jobsDir }

// Events returns the underlying SSE EventHub.
func (m *Manager) Events() *EventHub { return m.hub }

// History returns the persistent HistoryStore.
func (m *Manager) History() *HistoryStore { return m.history }

// RecoveredIDs returns the IDs of orphaned jobs recovered as failed at startup.
func (m *Manager) RecoveredIDs() []string { return m.history.RecoveredIDs() }

// HistoryUsage reports saved history count, byte footprint, and retention policy.
func (m *Manager) HistoryUsage() JobHistoryUsage { return m.history.Usage() }

// Submit validates, persists, queues (or immediately starts for queries), and returns the job snapshot.
func (m *Manager) Submit(req SubmitRequest) (*JobSnapshot, error) {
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

	jobID := req.ID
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
	m.submitting[jobID] = struct{}{}
	m.mu.Unlock()

	defer func() {
		m.mu.Lock()
		delete(m.submitting, jobID)
		m.mu.Unlock()
	}()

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
	rec := &JobRecord{
		Schema:    RecordSchema,
		ID:        jobID,
		Op:        req.Op,
		Kind:      kind,
		Params:    params,
		Status:    StatusQueued,
		Created:   JobTimestamp(m.now()),
		Card:      cloneBoolPtr(req.Card),
		ServerPID: os.Getpid(),
		Origin:    req.Origin.Clone(),
		RerunOf:   rerunOf,
	}

	if err := m.history.SaveAdmitted(rec); err != nil {
		return nil, err
	}

	mj := &managedJob{
		rec:                  rec,
		writeFolders:         normalizeWriteFolders(req.WriteFolders, params, m.opts.DefaultOutdir),
		approvedDownloadPlan: cloneStringPtr(req.ApprovedDownloadPlan),
		approvedOnlineOnly:   append([]string(nil), req.ApprovedOnlineOnly...),
		conversionEvidence:   cloneMap(req.ConversionEvidence),
		workspaceLease:       req.WorkspaceLease,
		doneCh:               make(chan struct{}),
	}

	m.mu.Lock()
	if m.closing {
		m.mu.Unlock()
		_ = os.Remove(filepath.Join(m.jobsDir, jobID+".json"))
		return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "stopping", Message: "The server is stopping."}
	}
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
	if ok && mj.rec.Done() {
		snap := m.snapshotLocked(mj)
		m.mu.Unlock()
		return snap, nil
	}
	var doneCh chan struct{}
	if ok {
		doneCh = mj.doneCh
	}
	m.mu.Unlock()

	if !ok {
		return m.Get(validID)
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
	m.mu.Lock()
	queueInfo := m.describeQueueLocked()
	live := make([]JobDetail, 0, len(m.jobs))
	for _, mj := range m.jobs {
		live = append(live, mj.rec.Detail(queueInfo[mj.rec.ID], includeInputs))
	}
	m.mu.Unlock()

	var saved []JobDetail
	if status == "" || Status(status).IsFinished() {
		saved = m.history.Details(status, includeInputs)
	}
	return MergeDetails(live, saved, status)
}

// SubscribeJob subscribes to SSE events for jobID after afterSeq (Last-Event-ID).
func (m *Manager) SubscribeJob(jobID string, afterSeq int64) (*JobSubscription, error) {
	snap, err := m.Get(jobID)
	if err != nil {
		return nil, err
	}
	rec := snap.Record()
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
	return m.hub.SubscribeJob(rec.ID, afterSeq, current), nil
}

// SubscribeGlobal subscribes to global job updates, optionally replaying current in-memory jobs.
func (m *Manager) SubscribeGlobal(replayCurrent bool) *GlobalSubscription {
	var replay []GlobalJobEvent
	if replayCurrent {
		m.mu.Lock()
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
		m.mu.Unlock()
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
		m.mu.Unlock()

		m.persistFinished(persistRec)
		return snap, nil
	}

	if _, already := m.cancelling[validID]; !already {
		m.cancelling[validID] = struct{}{}
		ts := JobTimestamp(m.now())
		mj.rec.CancelRequested = &ts
		m.publishLocked(mj.rec, JobEvent{
			Type:   "status",
			Time:   ts,
			Status: StatusCancelling,
		}, nil)
		if aw := m.active[validID]; aw != nil && aw.worker != nil {
			stopTarget = aw
		}
	}
	snap := m.snapshotLocked(mj)
	m.mu.Unlock()

	if stopTarget != nil {
		m.wg.Add(1)
		go func(id string, aw *activeWorker) {
			defer m.wg.Done()
			m.stopWorkerProcess(context.Background(), id, aw, m.opts.CancelGrace)
		}(validID, stopTarget)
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

// ReadLog returns a bounded UTF-8 snapshot of jobID's log file.
func (m *Manager) ReadLog(jobID string, tail int, maxBytes int64) ([]byte, bool, error) {
	logPath, err := m.LogPath(jobID)
	if err != nil {
		return nil, false, err
	}
	return ReadJobLog(logPath, tail, maxBytes)
}

// RemoveHistory deletes finished job records and logs from memory and disk without touching output files.
func (m *Manager) RemoveHistory(jobIDs []string, allFinished bool, strict bool) ([]string, error) {
	var targets []string
	if allFinished {
		saved := m.history.FinishedIDs()
		m.mu.Lock()
		seen := make(map[string]struct{}, len(saved)+len(m.jobs))
		for _, id := range saved {
			if !m.isActiveLocked(id) {
				if _, rem := m.removing[id]; !rem {
					seen[id] = struct{}{}
					targets = append(targets, id)
				}
			}
		}
		for id, mj := range m.jobs {
			if mj.rec.Done() && !m.isActiveLocked(id) {
				if _, dup := seen[id]; !dup {
					if _, rem := m.removing[id]; !rem {
						seen[id] = struct{}{}
						targets = append(targets, id)
					}
				}
			}
		}
		for _, id := range targets {
			m.removing[id] = struct{}{}
		}
		m.mu.Unlock()
	} else {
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
			targets = append(targets, id)
		}
		m.mu.Lock()
		for _, id := range targets {
			if m.isActiveLocked(id) {
				m.mu.Unlock()
				return nil, &RequestError{
					Status:  http.StatusConflict,
					Code:    "job_active",
					Message: fmt.Sprintf("Active job %s cannot be removed from history; cancel it first.", id),
				}
			}
			if _, rem := m.removing[id]; rem {
				m.mu.Unlock()
				return nil, &RequestError{
					Status:  http.StatusConflict,
					Code:    "job_busy",
					Message: "Job record is temporarily busy; try again.",
				}
			}
		}
		for _, id := range targets {
			m.removing[id] = struct{}{}
		}
		m.mu.Unlock()
	}

	if len(targets) == 0 {
		return []string{}, nil
	}

	defer func() {
		m.mu.Lock()
		for _, id := range targets {
			delete(m.removing, id)
		}
		m.mu.Unlock()
	}()

	inMemory := make(map[string]struct{})
	m.mu.Lock()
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

	diskRemoved, err := m.history.Remove(targets)
	if err != nil {
		return nil, err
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
		}
	}
	if strict && len(removed) == 0 {
		return nil, &RequestError{Status: http.StatusNotFound, Code: "unknown_job", Message: fmt.Sprintf("No job %q.", targets[0])}
	}
	return removed, nil
}

// Close gracefully shuts down the JobManager: stops admitting new jobs, cancels queued jobs,
// requests clean stop then process-tree termination on running workers, flushes durable records,
// closes all SSE subscribers, and releases the jobs directory owner lock.
func (m *Manager) Close(ctx context.Context) error {
	if ctx == nil {
		ctx = context.Background()
	}
	var closeErr error
	m.closeOnce.Do(func() {
		var (
			queuedPersist []*JobRecord
			activeStops   []struct {
				id string
				aw *activeWorker
			}
		)

		m.mu.Lock()
		m.closing = true
		code := "server_stopped"
		for _, id := range m.queue {
			if mj, ok := m.jobs[id]; ok && !mj.rec.Done() {
				m.finishLocked(mj, StatusCancelled, &JobError{
					Kind:    "cancelled",
					Code:    &code,
					Message: ServerStoppedMessage,
				})
				queuedPersist = append(queuedPersist, mj.rec.Clone())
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
				}{id: id, aw: aw})
			}
		}
		m.mu.Unlock()

		for _, rec := range queuedPersist {
			m.persistFinished(rec)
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
			go func(id string, aw *activeWorker) {
				defer m.wg.Done()
				m.stopWorkerProcess(ctx, id, aw, grace)
			}(item.id, item.aw)
		}

		waitDone := make(chan struct{})
		go func() {
			m.wg.Wait()
			close(waitDone)
		}()

		select {
		case <-waitDone:
		case <-ctx.Done():
			closeErr = ctx.Err()
			// Force-terminate any stubborn remaining workers and wait briefly for goroutines to unwind.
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

		m.hub.Close()
		m.ownerLock.Release()
	})
	return closeErr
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
	ts := JobTimestamp(m.now())
	mj.rec.Status = StatusRunning
	mj.rec.Started = &ts
	aw := &activeWorker{doneCh: make(chan struct{})}
	m.active[mj.rec.ID] = aw
	m.publishLocked(mj.rec, JobEvent{
		Type:   "status",
		Time:   ts,
		Status: StatusRunning,
	}, nil)

	req := m.buildWorkerRequest(mj)
	recCopy := mj.rec.Clone()

	m.wg.Add(1)
	go func() {
		defer m.wg.Done()
		m.launchWorker(mj, aw, recCopy, req)
	}()
}

func (m *Manager) buildWorkerRequest(mj *managedJob) WorkerRequest {
	var cfgPtr *string
	if m.opts.ConfigPath != "" {
		c := m.opts.ConfigPath
		cfgPtr = &c
	}
	var allowed []string
	if m.opts.Allowed != nil {
		allowed = append([]string(nil), m.opts.Allowed...)
	}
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
	approvedOnline := append([]string(nil), mj.approvedOnlineOnly...)
	if approvedOnline == nil {
		approvedOnline = []string{}
	}

	return WorkerRequest{
		Op:                   mj.rec.Op,
		WorkspaceLease:       mj.workspaceLease,
		Params:               cloneMap(mj.rec.Params),
		ConversionEvidence:   cloneMap(mj.conversionEvidence),
		ApprovedDownloadPlan: cloneStringPtr(mj.approvedDownloadPlan),
		ApprovedOnlineOnly:   approvedOnline,
		Config:               cfgPtr,
		WorkingCopyOverrides: overrides,
		Debug:                m.opts.Debug,
		Allowed:              allowed,
		LogInvocation:        mj.rec.Origin != nil,
		Card:                 card,
	}
}

func (m *Manager) launchWorker(mj *managedJob, aw *activeWorker, recSnapshot *JobRecord, req WorkerRequest) {
	jobID := mj.rec.ID
	logPath := filepath.Join(m.jobsDir, jobID+".log")

	var (
		logWriter  *BoundedLogWriter
		worker     WorkerProcess
		started    bool
		exitCode   *int
		signalName string
		result     map[string]any
		launchErr  error
	)

	defer func() {
		aw.markDone()
		if worker != nil {
			aw.stdinMu.Lock()
			if !aw.stdinGone && worker.Stdin() != nil {
				aw.stdinGone = true
				_ = worker.Stdin().Close()
			}
			aw.stdinMu.Unlock()
			if worker.Stdout() != nil {
				_ = worker.Stdout().Close()
			}
		}
		if logWriter != nil {
			_ = logWriter.Close()
		}
		m.completeWorker(mj, started, exitCode, signalName, result, launchErr)
	}()

	// Fast-abort if cancelled or closing before opening resources.
	m.mu.Lock()
	abortedEarly := m.closing || m.isCancellingLocked(jobID)
	m.mu.Unlock()
	if abortedEarly {
		return
	}

	var err error
	logWriter, err = OpenBoundedLog(logPath, m.opts.MaxLogBytes)
	if err != nil {
		launchErr = fmt.Errorf("Could not open the job log: %w", err)
		return
	}
	writeJobLogHeader(logWriter, recSnapshot)

	worker, err = m.spawner.Spawn(context.Background(), WorkerLaunchSpec{
		JobID:   jobID,
		Request: req,
		Stderr:  logWriter,
	})
	if err != nil {
		launchErr = fmt.Errorf("Could not start a worker: %w", err)
		return
	}

	reqLine, err := req.MarshalLine()
	if err != nil {
		launchErr = fmt.Errorf("Could not encode worker request: %w", err)
		_ = worker.Terminate(context.Background(), m.opts.KillGrace)
		_, _, _ = worker.Wait()
		return
	}

	aw.stdinMu.Lock()
	m.mu.Lock()
	if m.closing || m.isCancellingLocked(jobID) {
		m.mu.Unlock()
		aw.stdinGone = true
		if worker.Stdin() != nil {
			_ = worker.Stdin().Close()
		}
		aw.stdinMu.Unlock()
		_ = worker.Terminate(context.Background(), m.opts.KillGrace)
		_, _, _ = worker.Wait()
		return
	}
	aw.worker = worker
	m.mu.Unlock()

	// Persist running record before delivering request (matching jobs.py).
	_ = SaveRecord(m.jobsDir, recSnapshot)

	if worker.Stdin() == nil {
		aw.stdinMu.Unlock()
		launchErr = errors.New("Could not start the job: worker stdin is nil")
		_ = worker.Terminate(context.Background(), m.opts.KillGrace)
		_, _, _ = worker.Wait()
		return
	}
	if _, err := worker.Stdin().Write(reqLine); err != nil {
		aw.stdinMu.Unlock()
		launchErr = fmt.Errorf("Could not start the job: %w", err)
		_ = worker.Terminate(context.Background(), m.opts.KillGrace)
		_, _, _ = worker.Wait()
		return
	}
	started = true
	aw.stdinMu.Unlock()

	// Stream stdout JSONL events until EOF.
	if worker.Stdout() != nil {
		_ = ReadWorkerStream(
			worker.Stdout(),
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
					result = ev.Result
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
	}

	code, sig, _ := worker.Wait()
	exitCode = &code
	signalName = sig
}

func (m *Manager) stopWorkerProcess(ctx context.Context, _ string, aw *activeWorker, grace time.Duration) {
	aw.stopOnce.Do(func() {
		aw.stdinMu.Lock()
		w := aw.worker
		if w != nil && !aw.stdinGone && w.Stdin() != nil {
			aw.cancelSent = true
			_, _ = w.Stdin().Write([]byte("cancel\n"))
			aw.stdinGone = true
			_ = w.Stdin().Close()
		}
		aw.stdinMu.Unlock()

		if w == nil {
			return
		}
		if grace > 0 {
			timer := time.NewTimer(grace)
			select {
			case <-aw.doneCh:
				timer.Stop()
				return
			case <-timer.C:
			case <-ctx.Done():
				timer.Stop()
			}
		} else {
			select {
			case <-aw.doneCh:
				return
			default:
			}
		}

		// Worker did not exit within grace: terminate its entire process tree via runner.
		killCtx, killCancel := context.WithTimeout(context.Background(), m.opts.KillGrace+2*time.Second)
		defer killCancel()
		_ = w.Terminate(killCtx, m.opts.KillGrace)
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
	var persistRec *JobRecord

	m.mu.Lock()
	jobID := mj.rec.ID
	if _, active := m.active[jobID]; !active {
		m.mu.Unlock()
		return
	}

	if !started {
		mj.rec.Started = nil
	}

	_, cancelled := m.cancelling[jobID]

	if result != nil && launchErr == nil {
		statusStr, _ := result["status"].(string)
		var status Status
		switch statusStr {
		case "ok":
			status = StatusSucceeded
		case "cancelled":
			status = StatusCancelled
		default:
			status = StatusFailed
		}

		var repair *RepairHint
		if rawRepair, hasRepair := result["job_repair"]; hasRepair {
			delete(result, "job_repair")
			repair = parseRepairHint(rawRepair)
		}
		mj.rec.Result = cloneMap(result)
		if rawCode, ok := result["exit_code"].(float64); ok {
			c := int(rawCode)
			mj.rec.ExitCode = &c
		} else {
			mj.rec.ExitCode = cloneIntPtr(exitCode)
		}

		workerErr := parseJobError(result["error"])
		if status == StatusCancelled && m.closing {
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
			m.finishLocked(mj, StatusCancelled, &JobError{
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
			m.finishLocked(mj, StatusFailed, &JobError{
				Kind:    "failure",
				Message: launchErr.Error(),
			})
		default:
			code := 0
			if exitCode != nil {
				code = *exitCode
			}
			_, msg := UnexpectedExitMessage(code, signalName)
			m.finishLocked(mj, StatusFailed, &JobError{
				Kind:    "failure",
				Message: msg,
			})
		}
	}

	persistRec = mj.rec.Clone()
	delete(m.active, jobID)
	delete(m.cancelling, jobID)
	m.pumpLocked()
	m.mu.Unlock()

	m.persistFinished(persistRec)
}

func (m *Manager) finishLocked(mj *managedJob, status Status, jobErr *JobError) {
	now := m.now()
	ts := JobTimestamp(now)
	mj.rec.Status = status
	mj.rec.Finished = &ts
	if status == StatusCancelled {
		c := CancelledExitCode
		mj.rec.ExitCode = &c
	}
	if jobErr != nil {
		mj.rec.Error = jobErr.Clone()
	}
	m.publishLocked(mj.rec, JobEvent{
		Type:   "status",
		Time:   ts,
		Status: status,
	}, mj.rec.Error)
	mj.markDone()
}

func (m *Manager) persistFinished(rec *JobRecord) {
	if rec == nil {
		return
	}
	AppendCompletionNotes(filepath.Join(m.jobsDir, rec.ID+".log"), rec, m.now())
	_ = m.history.Save(rec)

	m.mu.Lock()
	if _, exists := m.jobs[rec.ID]; exists {
		m.finished = append(m.finished, rec.ID)
		for len(m.finished) > MaxFinishedJobs {
			evictID := m.finished[0]
			m.finished = m.finished[1:]
			if !m.isActiveLocked(evictID) {
				delete(m.jobs, evictID)
			}
		}
	}
	m.mu.Unlock()

	m.history.Prune(m.canReleaseHistory)
}

func (m *Manager) canReleaseHistory(jobID string, removeRecord bool) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.isActiveLocked(jobID) {
		return false
	}
	if _, rem := m.removing[jobID]; rem {
		return false
	}
	if removeRecord {
		if idx := indexOfString(m.finished, jobID); idx >= 0 {
			m.finished = append(m.finished[:idx], m.finished[idx+1:]...)
			delete(m.jobs, jobID)
		}
	}
	return true
}

func (m *Manager) publishLocked(rec *JobRecord, ev JobEvent, errRec *JobError) {
	m.hub.Publish(rec.ID, rec.Op, ev, errRec)
}

func (m *Manager) isCancellingLocked(jobID string) bool {
	_, ok := m.cancelling[jobID]
	return ok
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

func normalizeWriteFolders(explicit []string, params map[string]any, defaultOutdir string) []string {
	seen := make(map[string]struct{})
	var out []string
	add := func(p string) {
		trimmed := strings.TrimSpace(p)
		if trimmed == "" {
			return
		}
		cleaned := filepath.Clean(trimmed)
		if runtime.GOOS == "windows" {
			cleaned = strings.ToLower(cleaned)
		}
		if _, dup := seen[cleaned]; !dup {
			seen[cleaned] = struct{}{}
			out = append(out, cleaned)
		}
	}
	for _, f := range explicit {
		add(f)
	}
	if len(out) == 0 && params != nil {
		if outdir := strParam(params, "outdir"); outdir != "" {
			add(outdir)
		} else if defaultOutdir != "" {
			add(defaultOutdir)
		}
	}
	return out
}

func foldersOverlap(left, right []string) bool {
	sep := string(os.PathSeparator)
	for _, a := range left {
		if a == "" {
			continue
		}
		aPrefix := strings.TrimRight(a, sep) + sep
		for _, b := range right {
			if b == "" {
				continue
			}
			if a == b {
				return true
			}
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
