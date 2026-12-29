package jobs

import (
	"errors"
	"net/http"
	"os"
	"regexp"
	"runtime"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	// MaxJobIDLength bounds accepted job identifiers in history operations.
	MaxJobIDLength = 128
	// MaxHistoryRemoveIDs caps the number of job IDs accepted in one removal request.
	MaxHistoryRemoveIDs = 10_000
	pruneBatchSize      = 64
)

var (
	jobIDPattern = regexp.MustCompile(`^[A-Za-z0-9-]+$`)
	uuid4Pattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)
)

// ValidateJobID checks that jobID is a valid safe job identifier, matching validate_job_id().
func ValidateJobID(jobID string) (string, error) {
	if jobID == "" || len(jobID) > MaxJobIDLength || !jobIDPattern.MatchString(jobID) {
		return "", &RequestError{
			Status:  http.StatusBadRequest,
			Code:    "invalid_job_id",
			Message: "Invalid job ID.",
		}
	}
	return normCaseID(jobID), nil
}

// RequireUUIDv4 enforces client-supplied job IDs to be lowercase UUIDv4, matching job_paths.py.
func RequireUUIDv4(jobID string) error {
	if !uuid4Pattern.MatchString(jobID) {
		return &RequestError{
			Status:  http.StatusBadRequest,
			Code:    "invalid_job_id",
			Message: "Job ID must be a lowercase UUIDv4.",
		}
	}
	return nil
}

func normCaseID(id string) string {
	if runtime.GOOS == "windows" {
		return strings.ToLower(id)
	}
	return id
}

// HistoryPolicy configures minimum retained jobs and maximum history byte budget.
type HistoryPolicy struct {
	MinJobs  int
	MaxBytes int64
	// Explicit preserves caller-supplied zero values (e.g. MinJobs=0 or MaxBytes=0)
	// instead of substituting package defaults.
	Explicit bool
}

func normalizeHistoryPolicy(p HistoryPolicy) HistoryPolicy {
	if p.Explicit {
		if p.MinJobs < 0 {
			p.MinJobs = 0
		}
		if p.MaxBytes < 0 {
			p.MaxBytes = 0
		}
		return p
	}
	if p.MinJobs < 0 {
		p.MinJobs = 0
	}
	if p.MaxBytes <= 0 {
		p.MaxBytes = DefaultHistoryMaxBytes
	}
	if p.MinJobs == 0 && p.MaxBytes == DefaultHistoryMaxBytes {
		p.MinJobs = DefaultHistoryMinJobs
	}
	return p
}

type historyEntry struct {
	id      string
	status  Status
	summary JobSummary
	// Published details are immutable. Re-indexing replaces the history entry.
	detailFull   JobDetail
	detailPlain  JobDetail
	detailRemote JobDetail
	finished     string
	finishedNs   int64
	finishedSeq  uint64
	recordMtime  int64
	recordBytes  int64
	logBytes     int64
	keepRecord   bool
	coverage     *CoverageReceipt
	sex          *SexReceipt
}

type coverageIndexKey struct {
	path      string
	sizeBytes int64
}

func coverageReceiptIndexKey(r *CoverageReceipt) (coverageIndexKey, bool) {
	if r == nil || r.Summary.Scope != "whole_file" || r.Summary.MeanDepth == nil {
		return coverageIndexKey{}, false
	}
	if !isLocalAbsCoveragePath(r.InputPath) || !isLocalAbsCoveragePath(r.RequestedInput) {
		return coverageIndexKey{}, false
	}
	if r.CanonicalPath != "" && !isLocalAbsCoveragePath(r.CanonicalPath) {
		return coverageIndexKey{}, false
	}
	expected := r.InputPath
	if r.CanonicalPath != "" {
		expected = r.CanonicalPath
	}
	return coverageIndexKey{
		path:      normCoveragePath(expected),
		sizeBytes: r.SizeBytes,
	}, true
}

// HistoryStore manages durable 0600 job records in <stateDir>/jobs/ through a pinned
// confined *os.Root directory handle and a derived in-memory summary/detail/usage index
// rebuilt on startup (zero CGO).
type HistoryStore struct {
	directory   string
	root        *os.Root
	policy      HistoryPolicy
	allowed     []string
	maxLogBytes int64
	now         func() time.Time

	mu             sync.Mutex
	entries        map[string]*historyEntry
	coverageIndex  map[coverageIndexKey]map[string]*historyEntry
	sexIndex       map[coverageIndexKey]map[string]*historyEntry
	totalBytes     int64
	maxSeq         uint64
	rerunOrigins   map[string]struct{}
	pendingCleanup map[string]struct{}
	recoveredIDs   []string

	// Optional test hook at Save entry, before publication; set before concurrent use.
	onBeforeSave func(jobID string, status Status)
}

// NewHistoryStore initializes the persistent jobs directory (0700, refusing symlinks),
// cleans retired sidecars, recovers any orphaned queued/running records as interrupted,
// and rebuilds the index.
func NewHistoryStore(directory string, policy HistoryPolicy, nowFn func() time.Time) (*HistoryStore, error) {
	return newHistoryStore(directory, policy, nil, DefaultMaxLogBytes, nowFn)
}

func newHistoryStore(directory string, policy HistoryPolicy, allowed []string, maxLogBytes int64, nowFn func() time.Time) (*HistoryStore, error) {
	if directory == "" {
		return nil, errors.New("history directory is empty")
	}
	if nowFn == nil {
		nowFn = time.Now
	}
	if maxLogBytes <= 0 {
		maxLogBytes = DefaultMaxLogBytes
	}
	if !policy.Explicit && policy.MinJobs == 0 && policy.MaxBytes == 0 {
		policy = HistoryPolicy{
			MinJobs:  DefaultHistoryMinJobs,
			MaxBytes: DefaultHistoryMaxBytes,
		}
	} else {
		policy = normalizeHistoryPolicy(policy)
	}

	root, err := openConfinedJobsRoot(directory)
	if err != nil {
		return nil, err
	}

	var allowedCopy []string
	if allowed != nil {
		allowedCopy = make([]string, len(allowed))
		copy(allowedCopy, allowed)
	}

	h := &HistoryStore{
		directory:      directory,
		root:           root,
		policy:         policy,
		allowed:        allowedCopy,
		maxLogBytes:    maxLogBytes,
		now:            nowFn,
		entries:        make(map[string]*historyEntry),
		coverageIndex:  make(map[coverageIndexKey]map[string]*historyEntry),
		sexIndex:       make(map[coverageIndexKey]map[string]*historyEntry),
		rerunOrigins:   make(map[string]struct{}),
		pendingCleanup: make(map[string]struct{}),
	}

	if err := h.recoverAndIndex(); err != nil {
		_ = root.Close()
		return nil, err
	}
	return h, nil
}

// Close releases the pinned jobs directory handle.
func (h *HistoryStore) Close() error {
	if h == nil || h.root == nil {
		return nil
	}
	return h.root.Close()
}

// Directory returns the backing jobs directory path.
func (h *HistoryStore) Directory() string {
	return h.directory
}

// Root returns the pinned confined *os.Root handle for the jobs directory.
func (h *HistoryStore) Root() *os.Root {
	return h.root
}

// RecoveredIDs returns the IDs of orphaned queued/running records recovered as interrupted on startup.
func (h *HistoryStore) RecoveredIDs() []string {
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([]string(nil), h.recoveredIDs...)
}

// MaxSeq returns the highest persisted monotonic job sequence observed across surviving
// loaded, admitted, and saved records. Cross-restart monotonicity is relative to surviving
// persisted records on disk, which suffices for a strict total order over all surviving jobs.
func (h *HistoryStore) MaxSeq() uint64 {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.maxSeq
}

func (h *HistoryStore) recoverAndIndex() error {
	dirFile, err := h.root.Open(".")
	if err != nil {
		return err
	}
	dirEntries, err := dirFile.ReadDir(-1)
	_ = dirFile.Close()
	if err != nil {
		return err
	}

	// Phase 1: finish cleaning up any previously retired records.
	for _, de := range dirEntries {
		name := de.Name()
		if !strings.HasSuffix(name, ".json.retired") {
			continue
		}
		jobID := strings.TrimSuffix(name, ".json.retired")
		if jobIDPattern.MatchString(jobID) && len(jobID) <= MaxJobIDLength {
			h.cleanupRetiredJobLocked(jobID)
		}
	}

	// Phase 2a: stream durable *.json records, indexing finished jobs immediately so full
	// JobRecords are not retained in memory while still tracking the global maxSeq across
	// all records before recovering orphaned active jobs.
	var orphans []*JobRecord
	for _, de := range dirEntries {
		name := de.Name()
		if !strings.HasSuffix(name, ".json") {
			continue
		}
		jobID := strings.TrimSuffix(name, ".json")
		if !jobIDPattern.MatchString(jobID) || len(jobID) > MaxJobIDLength {
			continue
		}
		rec, rerr := readRecordInRoot(h.root, name)
		if rerr != nil || rec == nil || rec.ID != jobID {
			continue
		}
		if rec.CreatedSeq > h.maxSeq {
			h.maxSeq = rec.CreatedSeq
		}
		if rec.FinishedSeq > h.maxSeq {
			h.maxSeq = rec.FinishedSeq
		}
		if rec.RerunOf != nil && *rec.RerunOf != "" {
			h.rerunOrigins[*rec.RerunOf] = struct{}{}
		}
		if !rec.Done() {
			orphans = append(orphans, rec)
			continue
		}
		rec.PrepareReferenceIdentity(h.allowed)
		h.indexLocked(rec)
	}

	// Phase 2b: recover orphaned active jobs as interrupted in deterministic creation order
	// with strictly monotonic FinishedSeq > maxSeq to preserve retention protection.
	if len(orphans) > 0 {
		sort.Slice(orphans, func(i, j int) bool {
			return compareRecordCreatedAsc(orphans[i], orphans[j])
		})
		now := h.now().UTC()
		for _, rec := range orphans {
			rec.Status = StatusInterrupted
			if rec.Finished == nil || *rec.Finished == "" {
				ts := JobTimestamp(now)
				rec.Finished = &ts
				rec.FinishedNs = now.UnixNano()
			}
			if rec.FinishedSeq == 0 {
				h.maxSeq++
				rec.FinishedSeq = h.maxSeq
			}
			code := "server_restarted"
			msg := "The server stopped before the job finished; rerun it to resume from its completed steps."
			if rec.Op == RemoveSourceOp {
				msg = "Source removal was interrupted. Check the original path and the recovery folder before trying again."
			}
			rec.Error = &JobError{
				Kind:    "cancelled",
				Code:    &code,
				Message: msg,
			}
			AppendCompletionNotesInRoot(h.root, rec, now, h.maxLogBytes)
			if serr := saveRecordInRoot(h.root, rec); serr != nil {
				return serr
			}
			h.recoveredIDs = append(h.recoveredIDs, rec.ID)
			rec.PrepareReferenceIdentity(h.allowed)
			h.indexLocked(rec)
		}
		sort.Strings(h.recoveredIDs)
	}

	for originID := range h.rerunOrigins {
		if entry, ok := h.entries[originID]; ok {
			entry.keepRecord = true
		}
	}
	return nil
}

// SaveAdmitted prepares guarded metadata, validates any rerun origin, and persists a newly admitted job atomically.
func (h *HistoryStore) SaveAdmitted(rec *JobRecord) error {
	h.mu.Lock()
	defer h.mu.Unlock()

	rec.PrepareReferenceIdentity(h.allowed)
	if rec.RerunOf != nil && *rec.RerunOf != "" {
		origin := *rec.RerunOf
		if !jobIDPattern.MatchString(origin) || len(origin) > MaxJobIDLength {
			return &RequestError{Status: http.StatusNotFound, Code: "unknown_job", Message: "The previous job is no longer saved."}
		}
		if regularFileStatInRoot(h.root, origin+".json") == nil {
			return &RequestError{Status: http.StatusNotFound, Code: "unknown_job", Message: "The previous job is no longer saved."}
		}
		if err := saveRecordInRoot(h.root, rec); err != nil {
			return err
		}
		h.rerunOrigins[origin] = struct{}{}
		if entry, ok := h.entries[origin]; ok {
			entry.keepRecord = true
		}
		if rec.CreatedSeq > h.maxSeq {
			h.maxSeq = rec.CreatedSeq
		}
		return nil
	}
	if err := saveRecordInRoot(h.root, rec); err != nil {
		return err
	}
	if rec.CreatedSeq > h.maxSeq {
		h.maxSeq = rec.CreatedSeq
	}
	return nil
}

// RemoveUnadmittedRecord removes a newly admitted record if admission rolls back before publication.
func (h *HistoryStore) RemoveUnadmittedRecord(jobID string) {
	validID, err := ValidateJobID(jobID)
	if err != nil {
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	_ = removeInRootIfExists(h.root, validID+".json")
	_ = removeInRootIfExists(h.root, validID+".rerun")
}

// Save persists rec atomically to disk and updates the in-memory index.
func (h *HistoryStore) Save(rec *JobRecord) error {
	if h.onBeforeSave != nil {
		h.onBeforeSave(rec.ID, rec.Status)
	}
	rec.PrepareReferenceIdentity(h.allowed)
	if err := saveRecordInRoot(h.root, rec); err != nil {
		return err
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	h.indexLocked(rec)
	h.retryPendingCleanupsLocked()
	return nil
}

// Get loads a single durable record from disk (refusing symlinks and invalid IDs).
func (h *HistoryStore) Get(jobID string) (*JobRecord, error) {
	validID, err := ValidateJobID(jobID)
	if err != nil {
		return nil, err
	}
	rec, err := readRecordInRoot(h.root, validID+".json")
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	rec.PrepareReferenceIdentity(h.allowed)
	return rec, nil
}

// CheckSavedID rejects job IDs that already have a durable record (even a dangling symlink)
// or pending sidecar cleanup, matching JobHistory.check_saved_id().
func (h *HistoryStore) CheckSavedID(jobID string) error {
	validID, err := ValidateJobID(jobID)
	if err != nil {
		return err
	}
	if _, lerr := h.root.Lstat(validID + ".json"); lerr == nil {
		return &RequestError{Status: http.StatusConflict, Code: "job_id_in_use", Message: "Job ID is already in use."}
	} else if !errors.Is(lerr, os.ErrNotExist) {
		return lerr
	}

	h.mu.Lock()
	defer h.mu.Unlock()
	if len(h.pendingCleanup) == 0 {
		return nil
	}
	key := normCaseID(jobID)
	inPending := func() bool {
		for pending := range h.pendingCleanup {
			if normCaseID(pending) == key {
				return true
			}
		}
		return false
	}
	if !inPending() {
		return nil
	}
	h.retryPendingCleanupsLocked()
	if inPending() {
		return &RequestError{Status: http.StatusConflict, Code: "job_id_in_use", Message: "Job ID is already in use."}
	}
	return nil
}

// Summaries returns indexed job summaries filtered by optional status.
func (h *HistoryStore) Summaries(status string) []JobSummary {
	h.mu.Lock()
	defer h.mu.Unlock()
	out := make([]JobSummary, 0, len(h.entries))
	for _, entry := range h.entries {
		if status != "" && string(entry.status) != status {
			continue
		}
		out = append(out, entry.summary)
	}
	sort.Slice(out, func(i, j int) bool {
		return compareSummaryCreatedAsc(out[i], out[j])
	})
	return out
}

// Details returns indexed job details filtered by optional status.
func (h *HistoryStore) Details(status string, includeInputs bool) []JobDetail {
	view := localDetails
	if includeInputs {
		view = fullDetails
	}
	out, _ := mergeDetailPage(nil, h.detailSnapshots(status, view), status, 0, 0)
	return out
}

// RemoteDetails returns indexed strictly allowlisted remote job details filtered by optional status.
func (h *HistoryStore) RemoteDetails(status string) []JobDetail {
	out, _ := mergeDetailPage(nil, h.detailSnapshots(status, remoteDetails), status, 0, 0)
	return out
}

type detailView uint8

const (
	localDetails detailView = iota
	fullDetails
	remoteDetails
)

func (h *HistoryStore) detailSnapshots(status string, view detailView) []*JobDetail {
	h.mu.Lock()
	defer h.mu.Unlock()
	out := make([]*JobDetail, 0, len(h.entries))
	for _, entry := range h.entries {
		if status != "" && string(entry.status) != status {
			continue
		}
		switch view {
		case fullDetails:
			out = append(out, &entry.detailFull)
		case remoteDetails:
			out = append(out, &entry.detailRemote)
		default:
			out = append(out, &entry.detailPlain)
		}
	}
	return out
}

// Usage reports saved job count, total bytes (records + sidecars + logs), and retention policy.
func (h *HistoryStore) Usage() JobHistoryUsage {
	h.mu.Lock()
	defer h.mu.Unlock()
	return JobHistoryUsage{
		Jobs:     len(h.entries),
		Bytes:    h.totalBytes,
		MinJobs:  h.policy.MinJobs,
		MaxBytes: h.policy.MaxBytes,
	}
}

// FinishedIDs returns all indexed terminal job IDs.
func (h *HistoryStore) FinishedIDs() []string {
	h.mu.Lock()
	defer h.mu.Unlock()
	out := make([]string, 0, len(h.entries))
	for id, entry := range h.entries {
		if entry.status.IsFinished() {
			out = append(out, id)
		}
	}
	sort.Strings(out)
	return out
}

// MatchWholeFileCoverageCandidates queries the path+size coverage index for only the
// requested visible targets, retaining at most maxDigests newest distinct digest
// candidates per target without cloning CoverageSummary or Chromosomes.
func (h *HistoryStore) MatchWholeFileCoverageCandidates(
	targets []CoverageQueryTarget,
	mtimeMatches func(fileMtimeNs, receiptMtimeNs int64) bool,
	maxDigests int,
) map[string][]CoverageCandidate {
	if h == nil || len(targets) == 0 || maxDigests <= 0 {
		return nil
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if len(h.coverageIndex) == 0 {
		return nil
	}
	var out map[string][]CoverageCandidate
	for _, t := range targets {
		authPaths := targetAuthorizedPaths(t)
		if len(authPaths) == 0 {
			continue
		}
		sel := coverageTopDigests{limit: maxDigests}
		for p := range authPaths {
			bucket := h.coverageIndex[coverageIndexKey{path: p, sizeBytes: t.SizeBytes}]
			for _, entry := range bucket {
				if coverageReceiptMatchesTarget(entry.coverage, t, authPaths, mtimeMatches) {
					sel.consider(entry.coverage.candidate())
				}
			}
		}
		if len(sel.items) > 0 {
			if out == nil {
				out = make(map[string][]CoverageCandidate)
			}
			out[t.Key] = sel.items
		}
	}
	return out
}

// WholeFileCoverageSummaries clones CoverageSummary only for the requested winning job IDs.
func (h *HistoryStore) WholeFileCoverageSummaries(jobIDs []string) map[string]CoverageSummary {
	if h == nil || len(jobIDs) == 0 {
		return nil
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	out := make(map[string]CoverageSummary, len(jobIDs))
	for _, id := range jobIDs {
		if _, dup := out[id]; dup {
			continue
		}
		entry := h.entries[id]
		if entry == nil || entry.coverage == nil {
			continue
		}
		if entry.coverage.Summary.Scope != "whole_file" || entry.coverage.Summary.MeanDepth == nil {
			continue
		}
		out[id] = entry.coverage.Summary.Clone()
	}
	return out
}

// MatchSexCandidates queries the path+size observed-sex index for only the
// requested visible targets, retaining at most maxDigests newest distinct digest
// candidates per target.
func (h *HistoryStore) MatchSexCandidates(
	targets []CoverageQueryTarget,
	mtimeMatches func(fileMtimeNs, receiptMtimeNs int64) bool,
	maxDigests int,
) map[string][]SexCandidate {
	if h == nil || len(targets) == 0 || maxDigests <= 0 {
		return nil
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if len(h.sexIndex) == 0 {
		return nil
	}
	var out map[string][]SexCandidate
	for _, t := range targets {
		authPaths := targetAuthorizedPaths(t)
		if len(authPaths) == 0 {
			continue
		}
		sel := sexTopDigests{limit: maxDigests}
		for p := range authPaths {
			bucket := h.sexIndex[coverageIndexKey{path: p, sizeBytes: t.SizeBytes}]
			for _, entry := range bucket {
				if sexReceiptMatchesTarget(entry.sex, t, authPaths, mtimeMatches) {
					sel.consider(entry.sex.candidate())
				}
			}
		}
		if len(sel.items) > 0 {
			if out == nil {
				out = make(map[string][]SexCandidate)
			}
			out[t.Key] = sel.items
		}
	}
	return out
}

// SexEvidences returns verified observed SexEvidence only for the requested winning job IDs.
func (h *HistoryStore) SexEvidences(jobIDs []string) map[string]SexEvidence {
	if h == nil || len(jobIDs) == 0 {
		return nil
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	out := make(map[string]SexEvidence, len(jobIDs))
	for _, id := range jobIDs {
		if _, dup := out[id]; dup {
			continue
		}
		entry := h.entries[id]
		if entry == nil || entry.sex == nil {
			continue
		}
		if !entry.sex.Evidence.Supported() || entry.sex.Evidence.Declared {
			continue
		}
		out[id] = entry.sex.Evidence
	}
	return out
}

// Remove deletes finished durable job records and logs without touching user output files.
func (h *HistoryStore) Remove(jobIDs []string) ([]string, error) {
	seen := make(map[string]struct{}, len(jobIDs))
	candidates := make([]string, 0, len(jobIDs))
	for _, raw := range jobIDs {
		if !jobIDPattern.MatchString(raw) {
			continue
		}
		if _, dup := seen[raw]; dup {
			continue
		}
		seen[raw] = struct{}{}
		candidates = append(candidates, raw)
	}

	h.mu.Lock()
	defer h.mu.Unlock()
	h.retryPendingCleanupsLocked()
	if len(candidates) == 0 {
		return nil, nil
	}

	type target struct {
		id         string
		recordName string
		hasRecord  bool
	}
	targets := make([]target, 0, len(candidates))
	for _, id := range candidates {
		entry := h.entries[id]
		if entry != nil && !entry.status.IsFinished() {
			continue
		}
		recName := id + ".json"
		hasRecord := regularFileStatInRoot(h.root, recName) != nil
		if entry == nil && hasRecord {
			saved, rerr := readRecordInRoot(h.root, recName)
			if rerr != nil || saved == nil || saved.ID != id || !saved.Done() {
				continue
			}
		}
		if hasRecord || entry != nil {
			targets = append(targets, target{id: id, recordName: recName, hasRecord: hasRecord})
		}
	}
	if len(targets) == 0 {
		return nil, nil
	}

	type retiredPair struct {
		recordName  string
		retiredName string
	}
	retired := make([]retiredPair, 0, len(targets))
	rollback := func() {
		for i := len(retired) - 1; i >= 0; i-- {
			_ = h.root.Rename(retired[i].retiredName, retired[i].recordName)
		}
	}

	for _, t := range targets {
		if !t.hasRecord {
			continue
		}
		retName := t.recordName + ".retired"
		if err := h.root.Rename(t.recordName, retName); err != nil {
			rollback()
			return nil, err
		}
		retired = append(retired, retiredPair{recordName: t.recordName, retiredName: retName})
	}

	removed := make([]string, 0, len(targets))
	for _, t := range targets {
		h.deleteIndexLocked(t.id)
		delete(h.rerunOrigins, t.id)
		h.cleanupRetiredJobLocked(t.id)
		removed = append(removed, t.id)
	}
	return removed, nil
}

// Prune enforces policy.MinJobs and policy.MaxBytes by reclaiming oldest prunable jobs.
// release checks eligibility only; removed callbacks run after durable retirement.
func (h *HistoryStore) Prune(release func(jobID string, removeRecord bool) bool, removed ...func(string)) int {
	h.mu.Lock()
	defer h.mu.Unlock()

	h.retryPendingCleanupsLocked()
	if len(h.entries) <= h.policy.MinJobs || h.totalBytes <= h.policy.MaxBytes {
		return 0
	}

	nonInterrupted := make([]*historyEntry, 0, len(h.entries))
	for _, e := range h.entries {
		if e.status != StatusInterrupted {
			nonInterrupted = append(nonInterrupted, e)
		}
	}
	// Sort oldest-first: (finished, record_mtime, id).
	sort.Slice(nonInterrupted, func(i, j int) bool {
		return entryBefore(nonInterrupted[i], nonInterrupted[j])
	})

	protected := h.policy.MinJobs
	if protected >= len(nonInterrupted) {
		return 0
	}
	cutoffIdx := len(nonInterrupted) - protected
	candidates := make([]*historyEntry, 0, pruneBatchSize)
	for i := 0; i < cutoffIdx && len(candidates) < pruneBatchSize; i++ {
		e := nonInterrupted[i]
		if !e.keepRecord || e.logBytes > 0 {
			candidates = append(candidates, e)
		}
	}

	pruned := 0
	for _, e := range candidates {
		if h.totalBytes <= h.policy.MaxBytes {
			break
		}
		_, pinned := h.rerunOrigins[e.id]
		removeRecord := !(e.keepRecord || pinned)
		if release != nil && !release(e.id, removeRecord) {
			continue
		}
		logRemoved := removeInRootIfExists(h.root, e.id+".log")
		if removeRecord {
			recName := e.id + ".json"
			retName := recName + ".retired"
			if err := h.root.Rename(recName, retName); err != nil && !errors.Is(err, os.ErrNotExist) {
				continue
			}
			h.deleteIndexLocked(e.id)
			h.cleanupRetiredJobLocked(e.id)
			for _, notify := range removed {
				notify(e.id)
			}
			pruned++
		} else {
			if logRemoved && e.logBytes > 0 {
				h.totalBytes -= e.logBytes
				e.logBytes = 0
				pruned++
			}
			e.keepRecord = true
		}
	}
	return pruned
}

func entryBefore(a, b *historyEntry) bool {
	if cmp := compareOrderKey(
		orderKey{seq: a.finishedSeq, ns: a.finishedNs, ts: a.finished},
		orderKey{seq: b.finishedSeq, ns: b.finishedNs, ts: b.finished},
	); cmp != 0 {
		return cmp < 0
	}
	if a.recordMtime != b.recordMtime {
		return a.recordMtime < b.recordMtime
	}
	return a.id < b.id
}

func (h *HistoryStore) indexLocked(rec *JobRecord) {
	recInfo := regularFileStatInRoot(h.root, rec.ID+".json")
	if recInfo == nil {
		return
	}
	logInfo := regularFileStatInRoot(h.root, rec.ID+".log")
	rerunInfo := regularFileStatInRoot(h.root, rec.ID+".rerun")

	recBytes := recInfo.Size()
	if rerunInfo != nil {
		recBytes += rerunInfo.Size()
	}
	var logBytes int64
	if logInfo != nil {
		logBytes = logInfo.Size()
	}

	_, pinned := h.rerunOrigins[rec.ID]
	keep := rerunInfo != nil || pinned || rec.BatchMember || keepResultRecord(rec)

	if rec.CreatedSeq > h.maxSeq {
		h.maxSeq = rec.CreatedSeq
	}
	if rec.FinishedSeq > h.maxSeq {
		h.maxSeq = rec.FinishedSeq
	}

	finished := rec.Created
	finishedNs := rec.CreatedNs
	finishedSeq := rec.CreatedSeq
	if rec.Finished != nil && *rec.Finished != "" {
		finished = *rec.Finished
		finishedNs = rec.FinishedNs
		finishedSeq = rec.FinishedSeq
	}

	if prev, ok := h.entries[rec.ID]; ok {
		h.totalBytes -= prev.recordBytes + prev.logBytes
		h.unindexCoverageLocked(prev)
		h.unindexSexLocked(prev)
	}
	recMtime := recInfo.ModTime().UnixNano()
	entry := &historyEntry{
		id:           rec.ID,
		status:       rec.Status,
		summary:      rec.Summary(),
		detailFull:   rec.Detail(nil, true),
		detailPlain:  rec.Detail(nil, false),
		detailRemote: rec.RemoteDetail(nil),
		finished:     finished,
		finishedNs:   finishedNs,
		finishedSeq:  finishedSeq,
		recordMtime:  recMtime,
		recordBytes:  recBytes,
		logBytes:     logBytes,
		keepRecord:   keep,
		coverage:     ExtractCoverageReceipt(rec, recMtime, false),
		sex:          ExtractSexReceipt(rec, recMtime, false),
	}
	h.entries[rec.ID] = entry
	h.indexCoverageLocked(entry)
	h.indexSexLocked(entry)
	h.totalBytes += entry.recordBytes + entry.logBytes
}

func (h *HistoryStore) indexSexLocked(entry *historyEntry) {
	if entry == nil || entry.sex == nil {
		return
	}
	key, ok := sexReceiptIndexKey(entry.sex)
	if !ok {
		return
	}
	bucket := h.sexIndex[key]
	if bucket == nil {
		bucket = make(map[string]*historyEntry)
		h.sexIndex[key] = bucket
	}
	bucket[entry.id] = entry
}

func (h *HistoryStore) unindexSexLocked(entry *historyEntry) {
	if entry == nil || entry.sex == nil {
		return
	}
	key, ok := sexReceiptIndexKey(entry.sex)
	if !ok {
		return
	}
	if bucket := h.sexIndex[key]; bucket != nil {
		delete(bucket, entry.id)
		if len(bucket) == 0 {
			delete(h.sexIndex, key)
		}
	}
}

func (h *HistoryStore) indexCoverageLocked(entry *historyEntry) {
	if entry == nil || entry.coverage == nil {
		return
	}
	key, ok := coverageReceiptIndexKey(entry.coverage)
	if !ok {
		return
	}
	bucket := h.coverageIndex[key]
	if bucket == nil {
		bucket = make(map[string]*historyEntry)
		h.coverageIndex[key] = bucket
	}
	bucket[entry.id] = entry
}

func (h *HistoryStore) unindexCoverageLocked(entry *historyEntry) {
	if entry == nil || entry.coverage == nil {
		return
	}
	key, ok := coverageReceiptIndexKey(entry.coverage)
	if !ok {
		return
	}
	if bucket := h.coverageIndex[key]; bucket != nil {
		delete(bucket, entry.id)
		if len(bucket) == 0 {
			delete(h.coverageIndex, key)
		}
	}
}

func (h *HistoryStore) deleteIndexLocked(jobID string) {
	if prev, ok := h.entries[jobID]; ok {
		h.totalBytes -= prev.recordBytes + prev.logBytes
		if h.totalBytes < 0 {
			h.totalBytes = 0
		}
		h.unindexCoverageLocked(prev)
		h.unindexSexLocked(prev)
		delete(h.entries, jobID)
	}
}

func (h *HistoryStore) cleanupRetiredJobLocked(jobID string) bool {
	recordName := jobID + ".json"
	retiredName := recordName + ".retired"
	_, lerr := h.root.Lstat(recordName)
	hasRecord := lerr == nil
	if lerr != nil && !errors.Is(lerr, os.ErrNotExist) {
		h.pendingCleanup[jobID] = struct{}{}
		return false
	}
	var cleaned bool
	if hasRecord {
		cleaned = removeInRootIfExists(h.root, retiredName)
	} else {
		logCleaned := removeInRootIfExists(h.root, jobID+".log")
		rerunCleaned := removeInRootIfExists(h.root, jobID+".rerun")
		if logCleaned && rerunCleaned {
			cleaned = removeInRootIfExists(h.root, retiredName)
		} else {
			if _, serr := h.root.Lstat(retiredName); errors.Is(serr, os.ErrNotExist) {
				if f, cerr := h.root.OpenFile(retiredName, os.O_CREATE|os.O_WRONLY, privateFileMode); cerr == nil {
					_ = f.Close()
				}
			}
			cleaned = false
		}
	}
	if cleaned {
		delete(h.pendingCleanup, jobID)
	} else {
		h.pendingCleanup[jobID] = struct{}{}
	}
	return cleaned
}

func (h *HistoryStore) retryPendingCleanupsLocked() {
	for id := range h.pendingCleanup {
		h.cleanupRetiredJobLocked(id)
	}
}

func keepResultRecord(rec *JobRecord) bool {
	if rec.Result != nil {
		if outputs, ok := rec.Result["outputs"].([]any); ok {
			for _, item := range outputs {
				if isPublishedOutput(item) {
					return true
				}
			}
		}
		if details, ok := rec.Result["details"].(map[string]any); ok {
			for _, key := range []string{"conversion", "verification", "removal"} {
				if m, ok := details[key].(map[string]any); ok && len(m) > 0 {
					return true
				}
			}
		}
	}
	return (rec.Status == StatusFailed || rec.Status == StatusCancelled) &&
		!truthy(rec.Params["force"]) &&
		rec.IsDownload()
}

func isPublishedOutput(raw any) bool {
	m, ok := raw.(map[string]any)
	if !ok {
		return false
	}
	if exists, ok := m["exists"].(bool); ok && !exists {
		return false
	}
	path, _ := m["path"].(string)
	if path == "" {
		return false
	}
	if artifact, ok := m["artifact"].(map[string]any); ok {
		if retained, ok := artifact["retained"].(bool); ok && !retained {
			return false
		}
	}
	return true
}

func cloneJobDetail(d JobDetail) JobDetail {
	cp := d
	cp.Progress = d.Progress.Clone()
	cp.Error = d.Error.Clone()
	cp.ReferenceDownload = d.ReferenceDownload.Clone()
	cp.Inputs = d.Inputs.Clone()
	cp.Queue = d.Queue.Clone()
	cp.Origin = d.Origin.Clone()
	cp.Failure = d.Failure.Clone()
	return cp
}

// MergeSummaries merges live and saved JobSummary lists sorted by created ascending.
func MergeSummaries(live, saved []JobSummary, status string) []JobSummary {
	indexed := make(map[string]JobSummary, len(saved)+len(live))
	for _, s := range saved {
		indexed[s.ID] = s
	}
	for _, s := range live {
		if _, exists := indexed[s.ID]; !exists {
			indexed[s.ID] = s
		}
	}
	out := make([]JobSummary, 0, len(indexed))
	for _, s := range indexed {
		if status != "" && string(s.Status) != status {
			continue
		}
		out = append(out, s)
	}
	sort.Slice(out, func(i, j int) bool {
		return compareSummaryCreatedAsc(out[i], out[j])
	})
	return out
}

func mergeDetailPage(live []JobDetail, saved []*JobDetail, status string, offset, limit int) ([]JobDetail, bool) {
	ordered := saved
	if len(live) != 0 {
		indexed := make(map[string]struct{}, len(saved))
		for _, d := range saved {
			indexed[d.ID] = struct{}{}
		}
		for i := range live {
			d := &live[i]
			if _, exists := indexed[d.ID]; exists || status != "" && string(d.Status) != status {
				continue
			}
			ordered = append(ordered, d)
		}
	}
	if offset >= len(ordered) {
		return []JobDetail{}, false
	}
	sort.Slice(ordered, func(i, j int) bool {
		return compareDetailCreatedAsc(*ordered[i], *ordered[j])
	})
	end := len(ordered)
	if limit > 0 && limit < end-offset {
		end = offset + limit
	}
	page := make([]JobDetail, 0, end-offset)
	for _, d := range ordered[offset:end] {
		page = append(page, cloneJobDetail(*d))
	}
	return page, end < len(ordered)
}
