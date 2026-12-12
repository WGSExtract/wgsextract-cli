package jobs

import (
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	// MaxJobIDLength matches MAX_JOB_ID_LENGTH in src/wgsextract_cli/server/job_history.py.
	MaxJobIDLength = 128
	// MaxHistoryRemoveIDs matches MAX_HISTORY_REMOVE_IDS in src/wgsextract_cli/server/job_history.py.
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

// HistoryPolicy matches JobHistoryPolicy in src/wgsextract_cli/server/job_history.py.
type HistoryPolicy struct {
	MinJobs  int
	MaxBytes int64
}

func normalizeHistoryPolicy(p HistoryPolicy) HistoryPolicy {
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
	id          string
	status      Status
	summary     JobSummary
	detailFull  JobDetail
	detailPlain JobDetail
	finished    string
	recordMtime int64
	recordBytes int64
	logBytes    int64
	keepRecord  bool
}

// HistoryStore manages durable 0600 job records in <stateDir>/jobs/ and a derived in-memory
// summary/detail/usage index rebuilt on startup (zero CGO).
type HistoryStore struct {
	directory string
	policy    HistoryPolicy
	now       func() time.Time

	mu             sync.Mutex
	entries        map[string]*historyEntry
	totalBytes     int64
	rerunOrigins   map[string]struct{}
	pendingCleanup map[string]struct{}
	recoveredIDs   []string
}

// NewHistoryStore initializes the persistent jobs directory (0700), cleans retired sidecars,
// recovers any orphaned queued/running records as failed cleanly, and rebuilds the index.
func NewHistoryStore(directory string, policy HistoryPolicy, nowFn func() time.Time) (*HistoryStore, error) {
	if directory == "" {
		return nil, errors.New("history directory is empty")
	}
	if nowFn == nil {
		nowFn = time.Now
	}
	if policy.MinJobs == 0 && policy.MaxBytes == 0 {
		policy = HistoryPolicy{
			MinJobs:  DefaultHistoryMinJobs,
			MaxBytes: DefaultHistoryMaxBytes,
		}
	} else {
		policy = normalizeHistoryPolicy(policy)
	}

	if err := os.MkdirAll(directory, privateDirMode); err != nil {
		return nil, err
	}
	if runtime.GOOS != "windows" {
		if err := os.Chmod(directory, privateDirMode); err != nil {
			return nil, err
		}
	}

	h := &HistoryStore{
		directory:      directory,
		policy:         policy,
		now:            nowFn,
		entries:        make(map[string]*historyEntry),
		rerunOrigins:   make(map[string]struct{}),
		pendingCleanup: make(map[string]struct{}),
	}

	if err := h.recoverAndIndex(); err != nil {
		return nil, err
	}
	return h, nil
}

// Directory returns the backing jobs directory path.
func (h *HistoryStore) Directory() string {
	return h.directory
}

// RecoveredIDs returns the IDs of orphaned queued/running records marked failed on startup.
func (h *HistoryStore) RecoveredIDs() []string {
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([]string(nil), h.recoveredIDs...)
}

func (h *HistoryStore) recoverAndIndex() error {
	dirEntries, err := os.ReadDir(h.directory)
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
		if jobIDPattern.MatchString(jobID) {
			h.cleanupRetiredJobLocked(jobID)
		}
	}

	// Phase 2: load durable *.json records, recovering orphaned active jobs cleanly.
	now := h.now().UTC()
	for _, de := range dirEntries {
		name := de.Name()
		if !strings.HasSuffix(name, ".json") {
			continue
		}
		jobID := strings.TrimSuffix(name, ".json")
		if !jobIDPattern.MatchString(jobID) {
			continue
		}
		fullPath := filepath.Join(h.directory, name)
		rec, rerr := ReadRecord(fullPath)
		if rerr != nil || rec == nil || rec.ID != jobID {
			continue
		}
		if rec.RerunOf != nil && *rec.RerunOf != "" {
			h.rerunOrigins[*rec.RerunOf] = struct{}{}
		}
		if !rec.Done() {
			rec.Status = StatusFailed
			if rec.Finished == nil || *rec.Finished == "" {
				ts := JobTimestamp(now)
				rec.Finished = &ts
			}
			code := "server_restarted"
			msg := "The server stopped before the job finished; rerun it to resume from its completed steps."
			if rec.Op == RemoveSourceOp {
				msg = "Source removal was interrupted. Check the original path and the recovery folder before trying again."
			}
			rec.Error = &JobError{
				Kind:    "failure",
				Code:    &code,
				Message: msg,
			}
			AppendCompletionNotes(filepath.Join(h.directory, rec.ID+".log"), rec, now)
			if serr := SaveRecord(h.directory, rec); serr != nil {
				return serr
			}
			h.recoveredIDs = append(h.recoveredIDs, rec.ID)
		}
		h.indexLocked(rec)
	}
	sort.Strings(h.recoveredIDs)

	for originID := range h.rerunOrigins {
		if entry, ok := h.entries[originID]; ok {
			entry.keepRecord = true
		}
	}
	return nil
}

// SaveAdmitted validates any rerun origin and persists a newly admitted job atomically.
func (h *HistoryStore) SaveAdmitted(rec *JobRecord) error {
	h.mu.Lock()
	defer h.mu.Unlock()

	if rec.RerunOf != nil && *rec.RerunOf != "" {
		origin := *rec.RerunOf
		if !jobIDPattern.MatchString(origin) {
			return &RequestError{Status: http.StatusNotFound, Code: "unknown_job", Message: "The previous job is no longer saved."}
		}
		originPath := filepath.Join(h.directory, origin+".json")
		info, err := os.Lstat(originPath)
		if err != nil || !info.Mode().IsRegular() {
			return &RequestError{Status: http.StatusNotFound, Code: "unknown_job", Message: "The previous job is no longer saved."}
		}
		if err := SaveRecord(h.directory, rec); err != nil {
			return err
		}
		h.rerunOrigins[origin] = struct{}{}
		if entry, ok := h.entries[origin]; ok {
			entry.keepRecord = true
		}
		return nil
	}
	return SaveRecord(h.directory, rec)
}

// Save persists rec atomically to disk and updates the in-memory index.
func (h *HistoryStore) Save(rec *JobRecord) error {
	if err := SaveRecord(h.directory, rec); err != nil {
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
	rec, err := ReadRecord(filepath.Join(h.directory, validID+".json"))
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	return rec, nil
}

// CheckSavedID rejects job IDs that already have a durable record (even a dangling symlink)
// or pending sidecar cleanup, matching JobHistory.check_saved_id().
func (h *HistoryStore) CheckSavedID(jobID string) error {
	if _, err := ValidateJobID(jobID); err != nil {
		return err
	}
	dirAbs, err := filepath.Abs(h.directory)
	if err != nil {
		return err
	}
	recAbs, err := filepath.Abs(filepath.Join(dirAbs, jobID+".json"))
	if err != nil {
		return err
	}
	prefix := strings.TrimRight(dirAbs, string(os.PathSeparator)) + string(os.PathSeparator)
	if !strings.HasPrefix(recAbs, prefix) {
		return &RequestError{Status: http.StatusBadRequest, Code: "invalid_job_id", Message: "Job ID is outside the job store."}
	}
	if _, lerr := os.Lstat(recAbs); lerr == nil {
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
		if out[i].Created != out[j].Created {
			return out[i].Created < out[j].Created
		}
		return out[i].ID < out[j].ID
	})
	return out
}

// Details returns indexed job details filtered by optional status.
func (h *HistoryStore) Details(status string, includeInputs bool) []JobDetail {
	h.mu.Lock()
	defer h.mu.Unlock()
	out := make([]JobDetail, 0, len(h.entries))
	for _, entry := range h.entries {
		if status != "" && string(entry.status) != status {
			continue
		}
		if includeInputs {
			out = append(out, cloneJobDetail(entry.detailFull))
		} else {
			out = append(out, cloneJobDetail(entry.detailPlain))
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Created != out[j].Created {
			return out[i].Created < out[j].Created
		}
		return out[i].ID < out[j].ID
	})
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
		id        string
		record    string
		hasRecord bool
	}
	targets := make([]target, 0, len(candidates))
	for _, id := range candidates {
		entry := h.entries[id]
		if entry != nil && !entry.status.IsFinished() {
			continue
		}
		recPath := filepath.Join(h.directory, id+".json")
		hasRecord := regularFileStat(recPath) != nil
		if entry == nil && hasRecord {
			saved, rerr := ReadRecord(recPath)
			if rerr != nil || saved == nil || saved.ID != id || !saved.Done() {
				continue
			}
		}
		if hasRecord || entry != nil {
			targets = append(targets, target{id: id, record: recPath, hasRecord: hasRecord})
		}
	}
	if len(targets) == 0 {
		return nil, nil
	}

	type retiredPair struct {
		record  string
		retired string
	}
	retired := make([]retiredPair, 0, len(targets))
	rollback := func() {
		for i := len(retired) - 1; i >= 0; i-- {
			_ = os.Rename(retired[i].retired, retired[i].record)
		}
	}

	for _, t := range targets {
		if !t.hasRecord {
			continue
		}
		retPath := t.record + ".retired"
		if err := os.Rename(t.record, retPath); err != nil {
			rollback()
			return nil, err
		}
		retired = append(retired, retiredPair{record: t.record, retired: retPath})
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

// Prune enforces policy.MinJobs and policy.MaxBytes by reclaiming oldest prunable jobs,
// matching JobHistory._prune_batch() in job_history.py.
func (h *HistoryStore) Prune(release func(jobID string, removeRecord bool) bool) int {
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
		_ = removeFileIfExists(filepath.Join(h.directory, e.id+".log"))
		if removeRecord {
			recPath := filepath.Join(h.directory, e.id+".json")
			retPath := recPath + ".retired"
			if err := os.Rename(recPath, retPath); err != nil && !errors.Is(err, os.ErrNotExist) {
				continue
			}
			h.deleteIndexLocked(e.id)
			h.cleanupRetiredJobLocked(e.id)
			pruned++
		} else {
			if e.logBytes > 0 {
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
	if a.finished != b.finished {
		return a.finished < b.finished
	}
	if a.recordMtime != b.recordMtime {
		return a.recordMtime < b.recordMtime
	}
	return a.id < b.id
}

func (h *HistoryStore) indexLocked(rec *JobRecord) {
	recPath := filepath.Join(h.directory, rec.ID+".json")
	recInfo := regularFileStat(recPath)
	if recInfo == nil {
		return
	}
	logInfo := regularFileStat(filepath.Join(h.directory, rec.ID+".log"))
	rerunInfo := regularFileStat(filepath.Join(h.directory, rec.ID+".rerun"))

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

	finished := rec.Created
	if rec.Finished != nil && *rec.Finished != "" {
		finished = *rec.Finished
	}

	if prev, ok := h.entries[rec.ID]; ok {
		h.totalBytes -= prev.recordBytes + prev.logBytes
	}
	entry := &historyEntry{
		id:          rec.ID,
		status:      rec.Status,
		summary:     rec.Summary(),
		detailFull:  rec.Detail(nil, true),
		detailPlain: rec.Detail(nil, false),
		finished:    finished,
		recordMtime: recInfo.ModTime().UnixNano(),
		recordBytes: recBytes,
		logBytes:    logBytes,
		keepRecord:  keep,
	}
	h.entries[rec.ID] = entry
	h.totalBytes += entry.recordBytes + entry.logBytes
}

func (h *HistoryStore) deleteIndexLocked(jobID string) {
	if prev, ok := h.entries[jobID]; ok {
		h.totalBytes -= prev.recordBytes + prev.logBytes
		if h.totalBytes < 0 {
			h.totalBytes = 0
		}
		delete(h.entries, jobID)
	}
}

func (h *HistoryStore) cleanupRetiredJobLocked(jobID string) bool {
	recordPath := filepath.Join(h.directory, jobID+".json")
	retiredPath := recordPath + ".retired"
	_, lerr := os.Lstat(recordPath)
	hasRecord := lerr == nil
	if lerr != nil && !errors.Is(lerr, os.ErrNotExist) {
		h.pendingCleanup[jobID] = struct{}{}
		return false
	}
	var cleaned bool
	if hasRecord {
		cleaned = removeFileIfExists(retiredPath)
	} else {
		logCleaned := removeFileIfExists(filepath.Join(h.directory, jobID+".log"))
		rerunCleaned := removeFileIfExists(filepath.Join(h.directory, jobID+".rerun"))
		if logCleaned && rerunCleaned {
			cleaned = removeFileIfExists(retiredPath)
		} else {
			if _, serr := os.Lstat(retiredPath); errors.Is(serr, os.ErrNotExist) {
				if f, cerr := os.OpenFile(retiredPath, os.O_CREATE|os.O_WRONLY, privateFileMode); cerr == nil {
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

func regularFileStat(path string) os.FileInfo {
	info, err := os.Lstat(path)
	if err != nil || !info.Mode().IsRegular() {
		return nil
	}
	return info
}

func removeFileIfExists(path string) bool {
	err := os.Remove(path)
	return err == nil || errors.Is(err, os.ErrNotExist)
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

// MergeSummaries merges live and saved JobSummary lists sorted by created ascending,
// matching merge_listings() in job_history.py.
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
		if out[i].Created != out[j].Created {
			return out[i].Created < out[j].Created
		}
		return out[i].ID < out[j].ID
	})
	return out
}

// MergeDetails merges live and saved JobDetail lists sorted by created ascending,
// matching merge_listings() in job_history.py.
func MergeDetails(live, saved []JobDetail, status string) []JobDetail {
	indexed := make(map[string]JobDetail, len(saved)+len(live))
	for _, d := range saved {
		indexed[d.ID] = d
	}
	for _, d := range live {
		if _, exists := indexed[d.ID]; !exists {
			indexed[d.ID] = d
		}
	}
	out := make([]JobDetail, 0, len(indexed))
	for _, d := range indexed {
		if status != "" && string(d.Status) != status {
			continue
		}
		out = append(out, d)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Created != out[j].Created {
			return out[i].Created < out[j].Created
		}
		return out[i].ID < out[j].ID
	})
	return out
}
