package jobs

import (
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

const (
	// RecordSchema matches RECORD_SCHEMA in src/wgsextract_cli/server/job_record.py.
	RecordSchema = "wgsextract.job/1"
	// MaxJobEvents matches MAX_JOB_EVENTS in src/wgsextract_cli/server/job_record.py.
	MaxJobEvents = 1024
	// CancelledExitCode matches CANCELLED_EXIT_CODE in src/wgsextract_cli/server/jobs.py (Ctrl-C).
	CancelledExitCode = 130
	// DefaultMaxLogBytes caps per-job log growth on disk to protect against runaway tool output.
	DefaultMaxLogBytes int64 = 16 << 20 // 16 MiB
	// DefaultHistoryMinJobs matches DEFAULT_JOB_HISTORY_MIN_JOBS in settings_schema.py.
	DefaultHistoryMinJobs = 100
	// DefaultHistoryMaxBytes matches DEFAULT_JOB_HISTORY_MAX_BYTES in settings_schema.py.
	DefaultHistoryMaxBytes int64 = 64 << 20 // 64 MiB

	// RemoveSourceOp matches REMOVE in src/wgsextract_cli/api/_specs/_server_bam.py.
	RemoveSourceOp = "bam/remove-source"
	// ReferenceRemovalOp matches REFERENCE_REMOVAL in src/wgsextract_cli/server/operations.py.
	ReferenceRemovalOp = "ref/library-delete"
	// ServerStoppedMessage matches SERVER_STOPPED in src/wgsextract_cli/server/jobs.py.
	ServerStoppedMessage = "Stopped because WGS Extract shut down or restarted before the job finished. Run it again."

	privateFileMode os.FileMode = 0o600
	privateDirMode  os.FileMode = 0o700
	timestampLayout             = "2006-01-02T15:04:05+00:00"
)

// Kind identifies whether an operation is an immediate query or a queued job.
type Kind string

const (
	KindQuery Kind = "query"
	KindJob   Kind = "job"
)

// Status represents a job lifecycle state matching src/wgsextract_cli/server/transport.py.
type Status string

const (
	StatusQueued      Status = "queued"
	StatusRunning     Status = "running"
	StatusSucceeded   Status = "succeeded"
	StatusFailed      Status = "failed"
	StatusCancelled   Status = "cancelled"
	StatusInterrupted Status = "interrupted" // recognized terminal state for legacy Python records
	StatusCancelling  Status = "cancelling"  // transient SSE event status while stopping a worker
)

// IsFinished reports whether s is a terminal job state.
func (s Status) IsFinished() bool {
	switch s {
	case StatusSucceeded, StatusFailed, StatusCancelled, StatusInterrupted:
		return true
	default:
		return false
	}
}

// RequestError represents a structured HTTP-mappable error returned by job operations.
type RequestError struct {
	Status  int
	Code    string
	Message string
}

func (e *RequestError) Error() string {
	if e == nil {
		return ""
	}
	return e.Message
}

// WorkingCopyUsage reports temporary working-copy disk usage metrics from worker progress.
type WorkingCopyUsage struct {
	Bytes     int64   `json:"bytes"`
	IdleHours float64 `json:"idle_hours"`
}

// Clone returns a deep copy of w.
func (w *WorkingCopyUsage) Clone() *WorkingCopyUsage {
	if w == nil {
		return nil
	}
	cp := *w
	return &cp
}

// JobProgress matches JobProgress in src/wgsextract_cli/server/transport.py.
type JobProgress struct {
	Stage         string            `json:"stage,omitempty"`
	Message       string            `json:"message,omitempty"`
	Fraction      *float64          `json:"fraction,omitempty"`
	FractionScope string            `json:"fraction_scope,omitempty"`
	Step          string            `json:"step,omitempty"`
	StepStatus    string            `json:"step_status,omitempty"`
	BytesDone     *int64            `json:"bytes_done,omitempty"`
	BytesTotal    *int64            `json:"bytes_total,omitempty"`
	EtaS          *float64          `json:"eta_s,omitempty"`
	WorkingCopy   *WorkingCopyUsage `json:"working_copy,omitempty"`
}

// Clone returns a deep copy of p.
func (p *JobProgress) Clone() *JobProgress {
	if p == nil {
		return nil
	}
	cp := *p
	if p.Fraction != nil {
		v := *p.Fraction
		cp.Fraction = &v
	}
	if p.BytesDone != nil {
		v := *p.BytesDone
		cp.BytesDone = &v
	}
	if p.BytesTotal != nil {
		v := *p.BytesTotal
		cp.BytesTotal = &v
	}
	if p.EtaS != nil {
		v := *p.EtaS
		cp.EtaS = &v
	}
	cp.WorkingCopy = p.WorkingCopy.Clone()
	return &cp
}

// Equal reports whether p and other carry identical progress fields.
func (p *JobProgress) Equal(other *JobProgress) bool {
	if p == nil && other == nil {
		return true
	}
	if p == nil || other == nil {
		return false
	}
	if p.Stage != other.Stage ||
		p.Message != other.Message ||
		p.FractionScope != other.FractionScope ||
		p.Step != other.Step ||
		p.StepStatus != other.StepStatus {
		return false
	}
	if !floatPtrEqual(p.Fraction, other.Fraction) ||
		!int64PtrEqual(p.BytesDone, other.BytesDone) ||
		!int64PtrEqual(p.BytesTotal, other.BytesTotal) ||
		!floatPtrEqual(p.EtaS, other.EtaS) {
		return false
	}
	if (p.WorkingCopy == nil) != (other.WorkingCopy == nil) {
		return false
	}
	if p.WorkingCopy != nil && *p.WorkingCopy != *other.WorkingCopy {
		return false
	}
	return true
}

func floatPtrEqual(a, b *float64) bool {
	if a == nil && b == nil {
		return true
	}
	if a == nil || b == nil {
		return false
	}
	return *a == *b
}

func int64PtrEqual(a, b *int64) bool {
	if a == nil && b == nil {
		return true
	}
	if a == nil || b == nil {
		return false
	}
	return *a == *b
}

// RepairHint matches RepairHint in src/wgsextract_cli/server/transport.py.
type RepairHint struct {
	Op              string         `json:"op"`
	Path            string         `json:"path"`
	Params          map[string]any `json:"params"`
	RequiresConsent bool           `json:"requires_consent,omitempty"`
}

// Clone returns a deep copy of h.
func (h *RepairHint) Clone() *RepairHint {
	if h == nil {
		return nil
	}
	cp := *h
	cp.Params = cloneMap(h.Params)
	return &cp
}

// JobError matches JobError in src/wgsextract_cli/server/transport.py.
type JobError struct {
	Kind     string      `json:"kind,omitempty"`
	Message  string      `json:"message,omitempty"`
	Code     *string     `json:"code,omitempty"`
	RepairOp string      `json:"repair_op,omitempty"`
	Repair   *RepairHint `json:"repair,omitempty"`
}

// Clone returns a deep copy of e.
func (e *JobError) Clone() *JobError {
	if e == nil {
		return nil
	}
	cp := *e
	if e.Code != nil {
		v := *e.Code
		cp.Code = &v
	}
	cp.Repair = e.Repair.Clone()
	return &cp
}

// FailureAdvice matches FailureAdvice in src/wgsextract_cli/server/transport.py.
type FailureAdvice struct {
	Reason string   `json:"reason"`
	Tools  []string `json:"tools,omitempty"`
}

// Clone returns a deep copy of a.
func (a *FailureAdvice) Clone() *FailureAdvice {
	if a == nil {
		return nil
	}
	cp := *a
	if a.Tools != nil {
		cp.Tools = append([]string(nil), a.Tools...)
	}
	return &cp
}

// JobInvocation matches JobInvocation in src/wgsextract_cli/server/transport.py.
type JobInvocation struct {
	Argv    []string `json:"argv"`
	Shell   string   `json:"shell"`
	Command string   `json:"command"`
}

// Clone returns a deep copy of inv.
func (inv *JobInvocation) Clone() *JobInvocation {
	if inv == nil {
		return nil
	}
	cp := *inv
	if inv.Argv != nil {
		cp.Argv = append([]string(nil), inv.Argv...)
	}
	return &cp
}

// JobOrigin matches JobOrigin in src/wgsextract_cli/server/transport.py.
type JobOrigin struct {
	Surface  string   `json:"surface"`
	People   []string `json:"people,omitempty"`
	Position *int     `json:"position,omitempty"`
	Total    *int     `json:"total,omitempty"`
}

// Clone returns a deep copy of o.
func (o *JobOrigin) Clone() *JobOrigin {
	if o == nil {
		return nil
	}
	cp := *o
	if o.People != nil {
		cp.People = append([]string(nil), o.People...)
	}
	if o.Position != nil {
		v := *o.Position
		cp.Position = &v
	}
	if o.Total != nil {
		v := *o.Total
		cp.Total = &v
	}
	return &cp
}

// JobQueue matches JobQueue in src/wgsextract_cli/server/transport.py.
type JobQueue struct {
	Position    int    `json:"position"`
	Reason      string `json:"reason"`
	BlockingJob string `json:"blocking_job,omitempty"`
}

// Clone returns a deep copy of q.
func (q *JobQueue) Clone() *JobQueue {
	if q == nil {
		return nil
	}
	cp := *q
	return &cp
}

// JobInputs matches JobInputs in src/wgsextract_cli/server/transport.py.
type JobInputs struct {
	Paths          []string `json:"paths"`
	SampleSelected bool     `json:"sample_selected"`
}

// Clone returns a deep copy of ji.
func (ji *JobInputs) Clone() *JobInputs {
	if ji == nil {
		return nil
	}
	cp := *ji
	if ji.Paths != nil {
		cp.Paths = append([]string(nil), ji.Paths...)
	}
	return &cp
}

// ReferenceDownload matches ReferenceDownload in src/wgsextract_cli/server/download_transport.py.
type ReferenceDownload struct {
	Code    string `json:"code"`
	Library string `json:"library"`
}

// Clone returns a deep copy of rd.
func (rd *ReferenceDownload) Clone() *ReferenceDownload {
	if rd == nil {
		return nil
	}
	cp := *rd
	return &cp
}

// JobEvent matches JobEvent in src/wgsextract_cli/server/transport.py (flat status/progress frame).
type JobEvent struct {
	Seq           int64             `json:"seq"`
	Type          string            `json:"type"`
	Time          string            `json:"time"`
	Status        Status            `json:"status,omitempty"`
	Stage         string            `json:"stage,omitempty"`
	Message       string            `json:"message,omitempty"`
	Fraction      *float64          `json:"fraction,omitempty"`
	FractionScope string            `json:"fraction_scope,omitempty"`
	Step          string            `json:"step,omitempty"`
	StepStatus    string            `json:"step_status,omitempty"`
	BytesDone     *int64            `json:"bytes_done,omitempty"`
	BytesTotal    *int64            `json:"bytes_total,omitempty"`
	EtaS          *float64          `json:"eta_s,omitempty"`
	WorkingCopy   *WorkingCopyUsage `json:"working_copy,omitempty"`
}

// Clone returns a deep copy of ev.
func (ev JobEvent) Clone() JobEvent {
	cp := ev
	if ev.Fraction != nil {
		v := *ev.Fraction
		cp.Fraction = &v
	}
	if ev.BytesDone != nil {
		v := *ev.BytesDone
		cp.BytesDone = &v
	}
	if ev.BytesTotal != nil {
		v := *ev.BytesTotal
		cp.BytesTotal = &v
	}
	if ev.EtaS != nil {
		v := *ev.EtaS
		cp.EtaS = &v
	}
	cp.WorkingCopy = ev.WorkingCopy.Clone()
	return cp
}

// ProgressEvent constructs a JobEvent from a JobProgress payload.
func ProgressEvent(seq int64, ts string, progress *JobProgress) JobEvent {
	ev := JobEvent{
		Seq:  seq,
		Type: "progress",
		Time: ts,
	}
	if progress != nil {
		p := progress.Clone()
		ev.Stage = p.Stage
		ev.Message = p.Message
		ev.Fraction = p.Fraction
		ev.FractionScope = p.FractionScope
		ev.Step = p.Step
		ev.StepStatus = p.StepStatus
		ev.BytesDone = p.BytesDone
		ev.BytesTotal = p.BytesTotal
		ev.EtaS = p.EtaS
		ev.WorkingCopy = p.WorkingCopy
	}
	return ev
}

// JobSummary matches JobSummary in src/wgsextract_cli/server/transport.py.
type JobSummary struct {
	ID       string `json:"id"`
	Op       string `json:"op"`
	Status   Status `json:"status"`
	Created  string `json:"created"`
	Finished string `json:"finished,omitempty"`
	Lane     string `json:"lane,omitempty"`
}

// JobDetail matches JobDetail in src/wgsextract_cli/server/transport.py.
type JobDetail struct {
	ID                 string             `json:"id"`
	Op                 string             `json:"op"`
	Kind               Kind               `json:"kind"`
	Status             Status             `json:"status"`
	Created            string             `json:"created"`
	SupportsStepResume bool               `json:"supports_step_resume"`
	OutputCount        int                `json:"output_count"`
	WarningCount       int                `json:"warning_count"`
	Lane               string             `json:"lane,omitempty"`
	Started            string             `json:"started,omitempty"`
	Finished           string             `json:"finished,omitempty"`
	CancelRequested    string             `json:"cancel_requested,omitempty"`
	Progress           *JobProgress       `json:"progress,omitempty"`
	Error              *JobError          `json:"error,omitempty"`
	RerunOf            string             `json:"rerun_of,omitempty"`
	ReferenceDownload  *ReferenceDownload `json:"reference_download,omitempty"`
	Inputs             *JobInputs         `json:"inputs,omitempty"`
	BatchMember        bool               `json:"batch_member,omitempty"`
	Queue              *JobQueue          `json:"queue,omitempty"`
	Origin             *JobOrigin         `json:"origin,omitempty"`
	Failure            *FailureAdvice     `json:"failure,omitempty"`
	ReviewDownload     bool               `json:"review_download,omitempty"`
	Destructive        bool               `json:"destructive,omitempty"`
	AnalysisKey        string             `json:"analysis_key,omitempty"`
}

// JobView matches Job in src/wgsextract_cli/server/transport.py.
type JobView struct {
	ID              string            `json:"id"`
	Op              string            `json:"op"`
	Kind            Kind              `json:"kind"`
	Status          Status            `json:"status"`
	Created         string            `json:"created"`
	Lane            string            `json:"lane,omitempty"`
	Started         string            `json:"started,omitempty"`
	Finished        string            `json:"finished,omitempty"`
	ExitCode        *int              `json:"exit_code,omitempty"`
	Error           *JobError         `json:"error,omitempty"`
	Progress        *JobProgress      `json:"progress,omitempty"`
	WorkingCopy     *WorkingCopyUsage `json:"working_copy,omitempty"`
	Result          map[string]any    `json:"result,omitempty"`
	CancelRequested string            `json:"cancel_requested,omitempty"`
	Params          map[string]any    `json:"params,omitempty"`
	RecipeSelector  string            `json:"recipe_selector,omitempty"`
	YSexOverride    bool              `json:"y_sex_override,omitempty"`
	RerunOf         string            `json:"rerun_of,omitempty"`
	Invocation      *JobInvocation    `json:"invocation,omitempty"`
	Inputs          *JobInputs        `json:"inputs,omitempty"`
	BatchMember     bool              `json:"batch_member,omitempty"`
	Queue           *JobQueue         `json:"queue,omitempty"`
	Origin          *JobOrigin        `json:"origin,omitempty"`
	Failure         *FailureAdvice    `json:"failure,omitempty"`
	ReviewDownload  bool              `json:"review_download,omitempty"`
	Destructive     bool              `json:"destructive,omitempty"`
}

// JobHistoryUsage matches JobHistoryUsage in src/wgsextract_cli/server/transport.py.
type JobHistoryUsage struct {
	Jobs     int   `json:"jobs"`
	Bytes    int64 `json:"bytes"`
	MinJobs  int   `json:"min_jobs"`
	MaxBytes int64 `json:"max_bytes"`
}

// JobRecord is the durable on-disk representation saved at <stateDir>/jobs/<id>.json,
// matching Job.record() in src/wgsextract_cli/server/job_record.py.
type JobRecord struct {
	Schema              string            `json:"schema"`
	ID                  string            `json:"id"`
	Op                  string            `json:"op"`
	Kind                Kind              `json:"kind"`
	Params              map[string]any    `json:"params"`
	Status              Status            `json:"status"`
	Created             string            `json:"created"`
	Started             *string           `json:"started"`
	Finished            *string           `json:"finished"`
	ExitCode            *int              `json:"exit_code"`
	Error               *JobError         `json:"error"`
	Progress            *JobProgress      `json:"progress"`
	WorkingCopy         *WorkingCopyUsage `json:"working_copy,omitempty"`
	Result              map[string]any    `json:"result"`
	CancelRequested     *string           `json:"cancel_requested"`
	Card                *bool             `json:"card"`
	ServerPID           int               `json:"server_pid"`
	ConversionSignature *string           `json:"conversion_signature,omitempty"`
	BatchMember         bool              `json:"batch_member,omitempty"`
	Invocation          *JobInvocation    `json:"invocation,omitempty"`
	Origin              *JobOrigin        `json:"origin,omitempty"`

	// RerunOf is persisted in the sibling <id>.rerun sidecar, matching save_record() in job_record.py.
	RerunOf *string `json:"-"`

	// Transient metadata computed in memory and never serialized to <id>.json.
	ReferenceIdentity *ReferenceDownload `json:"-"`
}

// Clone returns a deep copy of rec.
func (rec *JobRecord) Clone() *JobRecord {
	if rec == nil {
		return nil
	}
	cp := *rec
	cp.Params = cloneMap(rec.Params)
	if cp.Params == nil {
		cp.Params = map[string]any{}
	}
	cp.Started = cloneStringPtr(rec.Started)
	cp.Finished = cloneStringPtr(rec.Finished)
	cp.ExitCode = cloneIntPtr(rec.ExitCode)
	cp.Error = rec.Error.Clone()
	cp.Progress = rec.Progress.Clone()
	cp.WorkingCopy = rec.WorkingCopy.Clone()
	cp.Result = cloneMap(rec.Result)
	cp.CancelRequested = cloneStringPtr(rec.CancelRequested)
	cp.Card = cloneBoolPtr(rec.Card)
	cp.ConversionSignature = cloneStringPtr(rec.ConversionSignature)
	cp.Invocation = rec.Invocation.Clone()
	cp.Origin = rec.Origin.Clone()
	cp.RerunOf = cloneStringPtr(rec.RerunOf)
	cp.ReferenceIdentity = rec.ReferenceIdentity.Clone()
	return &cp
}

// Done reports whether the job has reached a terminal state.
func (rec *JobRecord) Done() bool {
	return rec != nil && rec.Status.IsFinished()
}

// IsDownload reports whether this job belongs to the download lane, matching download_jobs.py.
func (rec *JobRecord) IsDownload() bool {
	if rec == nil {
		return false
	}
	return IsDownload(rec.Op, rec.Params)
}

// Summary projects rec to JobSummary.
func (rec *JobRecord) Summary() JobSummary {
	s := JobSummary{
		ID:      rec.ID,
		Op:      rec.Op,
		Status:  rec.Status,
		Created: rec.Created,
	}
	if rec.Finished != nil {
		s.Finished = *rec.Finished
	}
	if rec.IsDownload() {
		s.Lane = "download"
	}
	return s
}

// Detail projects rec to JobDetail. When includeInputs is false (e.g. remote/unauthenticated reads),
// local input paths, analysis_key, and origin.people are omitted to match job_api.py:list_jobs.
func (rec *JobRecord) Detail(queue *JobQueue, includeInputs bool) JobDetail {
	outputsLen := 0
	warningsLen := 0
	if rec.Result != nil {
		if list, ok := rec.Result["outputs"].([]any); ok {
			outputsLen = len(list)
		}
		if list, ok := rec.Result["warnings"].([]any); ok {
			warningsLen = len(list)
		}
	}
	d := JobDetail{
		ID:                 rec.ID,
		Op:                 rec.Op,
		Kind:               rec.Kind,
		Status:             rec.Status,
		Created:            rec.Created,
		SupportsStepResume: SupportsStepResume(rec.Params),
		OutputCount:        outputsLen,
		WarningCount:       warningsLen,
		Progress:           rec.Progress.Clone(),
		Error:              rec.Error.Clone(),
		BatchMember:        rec.BatchMember,
		Queue:              queue.Clone(),
		Destructive:        JobDeletesData(rec.Op, rec.Params),
		Failure:            AdviceFor(rec.Status, rec.Error, rec.ExitCode, rec.Op),
	}
	if rec.IsDownload() {
		d.Lane = "download"
		d.ReferenceDownload = rec.ReferenceIdentity.Clone()
	} else if rec.Kind == KindJob && CanReview(rec.Op, rec.Params) {
		d.ReviewDownload = true
	}
	if rec.Started != nil {
		d.Started = *rec.Started
	}
	if rec.Finished != nil {
		d.Finished = *rec.Finished
	}
	if rec.CancelRequested != nil {
		d.CancelRequested = *rec.CancelRequested
	}
	if rec.RerunOf != nil {
		d.RerunOf = *rec.RerunOf
	}
	if rec.Origin != nil {
		origin := rec.Origin.Clone()
		if !includeInputs {
			origin.People = nil
		}
		d.Origin = origin
	}
	if includeInputs {
		if inputs := DisplayInputs(rec.Op, rec.Params); inputs != nil {
			d.Inputs = inputs
		}
	}
	return d
}

// ViewOptions controls desktop vs redacted remote serialization of a JobSnapshot.
type ViewOptions struct {
	// Full includes params and verbose result fields (provenance, schema). Ignored when RedactRemote is true.
	Full bool
	// IncludeInvocation includes the recorded CLI command (loopback desktop only). Ignored when RedactRemote is true.
	IncludeInvocation bool
	// IncludeInputs includes recorded input paths and origin.people (loopback desktop only). Ignored when RedactRemote is true.
	IncludeInputs bool
	// RedactRemote enforces strict remote-session redaction (no params, no invocation, no inputs,
	// no origin.people, no verbose provenance/schema, no local repair/file paths).
	RedactRemote bool
}

// JobSnapshot is an immutable point-in-time snapshot of a job, matching JobSnapshot in job_record.py.
type JobSnapshot struct {
	rec   *JobRecord
	queue *JobQueue
}

// NewJobSnapshot builds an immutable deep-copied snapshot of rec.
func NewJobSnapshot(rec *JobRecord, queue *JobQueue) *JobSnapshot {
	return &JobSnapshot{
		rec:   rec.Clone(),
		queue: queue.Clone(),
	}
}

func (s *JobSnapshot) ID() string             { return s.rec.ID }
func (s *JobSnapshot) Op() string             { return s.rec.Op }
func (s *JobSnapshot) Kind() Kind             { return s.rec.Kind }
func (s *JobSnapshot) Status() Status         { return s.rec.Status }
func (s *JobSnapshot) Done() bool             { return s.rec.Done() }
func (s *JobSnapshot) IsDownload() bool       { return s.rec.IsDownload() }
func (s *JobSnapshot) Card() *bool            { return cloneBoolPtr(s.rec.Card) }
func (s *JobSnapshot) Origin() *JobOrigin     { return s.rec.Origin.Clone() }
func (s *JobSnapshot) Error() *JobError       { return s.rec.Error.Clone() }
func (s *JobSnapshot) ExitCode() *int         { return cloneIntPtr(s.rec.ExitCode) }
func (s *JobSnapshot) Params() map[string]any { return cloneMap(s.rec.Params) }
func (s *JobSnapshot) Record() *JobRecord     { return s.rec.Clone() }
func (s *JobSnapshot) Summary() JobSummary    { return s.rec.Summary() }
func (s *JobSnapshot) Detail(includeInputs bool) JobDetail {
	return s.rec.Detail(s.queue, includeInputs)
}

// View projects the snapshot according to opts, enforcing desktop vs redacted remote parity
// with Job.view() and JobSnapshot.view() in src/wgsextract_cli/server/job_record.py.
func (s *JobSnapshot) View(opts ViewOptions) JobView {
	full := opts.Full && !opts.RedactRemote
	includeInvocation := opts.IncludeInvocation && !opts.RedactRemote
	includeInputs := opts.IncludeInputs && !opts.RedactRemote

	rec := s.rec
	view := JobView{
		ID:          rec.ID,
		Op:          rec.Op,
		Kind:        rec.Kind,
		Status:      rec.Status,
		Created:     rec.Created,
		ExitCode:    cloneIntPtr(rec.ExitCode),
		Error:       rec.Error.Clone(),
		Progress:    rec.Progress.Clone(),
		WorkingCopy: rec.WorkingCopy.Clone(),
		BatchMember: rec.BatchMember,
		Queue:       s.queue.Clone(),
		Destructive: JobDeletesData(rec.Op, rec.Params),
		Failure:     AdviceFor(rec.Status, rec.Error, rec.ExitCode, rec.Op),
	}
	if rec.IsDownload() {
		view.Lane = "download"
	} else if CanReview(rec.Op, rec.Params) {
		view.ReviewDownload = true
	}
	if rec.Started != nil {
		view.Started = *rec.Started
	}
	if rec.Finished != nil {
		view.Finished = *rec.Finished
	}
	if rec.CancelRequested != nil {
		view.CancelRequested = *rec.CancelRequested
	}
	if rec.RerunOf != nil {
		view.RerunOf = *rec.RerunOf
	}
	if includeInvocation && rec.Invocation != nil {
		view.Invocation = rec.Invocation.Clone()
	}
	if includeInputs {
		if inputs := DisplayInputs(rec.Op, rec.Params); inputs != nil {
			view.Inputs = inputs
		}
	}
	if rec.Origin != nil {
		origin := rec.Origin.Clone()
		if !includeInputs {
			origin.People = nil
		}
		view.Origin = origin
	}

	if full {
		view.Params = cloneMap(rec.Params)
		if view.Params == nil {
			view.Params = map[string]any{}
		}
		if rec.Result != nil {
			view.Result = cloneMap(rec.Result)
		}
	} else {
		if sel := recipeSelector(rec.Op, rec.Params); sel != "" {
			view.RecipeSelector = sel
		}
		if isYLineageCommand(rec.Op) && boolParam(rec.Params, "force") {
			view.YSexOverride = true
		}
		if rec.Result != nil {
			view.Result = compactResult(rec.Result, opts.RedactRemote)
		}
		if opts.RedactRemote && view.Error != nil && view.Error.Repair != nil {
			// Strip local filesystem paths from remote error repair hints.
			view.Error.Repair = nil
		}
	}
	return view
}

// JobTimestamp formats t in UTC RFC3339 seconds matching job_timestamp() in job_record.py.
func JobTimestamp(t time.Time) string {
	return t.UTC().Format(timestampLayout)
}

// SupportsStepResume matches supports_step_resume() in job_record.py.
func SupportsStepResume(params map[string]any) bool {
	if params == nil {
		return false
	}
	_, hasRestart := params["restart"]
	_, hasForceSteps := params["force_steps"]
	return hasRestart && hasForceSteps && !truthy(params["dry_run"])
}

var (
	downloadInstallers = map[string]struct{}{
		"example-genome/download": {},
		"ref/aadr":                {},
		"ref/alphamissense":       {},
		"ref/ancestry":            {},
		"ref/bootstrap":           {},
		"ref/cadd":                {},
		"ref/clinvar":             {},
		"ref/dbsnp":               {},
		"ref/gene-map":            {},
		"ref/gerp":                {},
		"ref/gnomad-sv":           {},
		"ref/imputation":          {},
		"ref/library":             {},
		"ref/pharmgkb":            {},
		"ref/phylop":              {},
		"ref/revel":               {},
		"ref/somalier":            {},
		"ref/spliceai":            {},
		"vep/download":            {},
	}
	optInDownloadInstallers = map[string]struct{}{
		"ref/acmg-data":  {},
		"ref/cytobands":  {},
		"ref/gnomad":     {},
		"ref/gtex":       {},
		"ref/regulatory": {},
	}
	readsExtractPresets = map[string]struct{}{
		"mt":       {},
		"y":        {},
		"ymt":      {},
		"unmapped": {},
	}
	yLineageCommands = map[string]struct{}{
		"lineage y":         {},
		"lineage y-str":     {},
		"lineage y-private": {},
	}
	displayInputFieldNames = []string{
		"proband", "vcf_input", "input", "inputs", "r1",
		"alignment", "directory", "father", "gvcf", "input2",
		"mother", "paths", "r2", "vcf_inputs",
	}
	sampleSelectorFields = []string{"sample", "sample_name"}
)

// IsDownload classifies explicit public-data downloads, matching src/wgsextract_cli/server/download_jobs.py.
func IsDownload(op string, params map[string]any) bool {
	if truthy(params["delete"]) || truthy(params["dry_run"]) {
		return false
	}
	if _, ok := downloadInstallers[op]; ok {
		return true
	}
	if op == "ref/test-genome" {
		return boolParam(params, "install")
	}
	if op == "ref/ybrowse" {
		return !truthy(params["snapshot"]) && !truthy(params["grch37"])
	}
	if op == "ref/regulatory" && truthy(params["bed"]) {
		return false
	}
	if _, ok := optInDownloadInstallers[op]; ok {
		return boolParam(params, "download")
	}
	return false
}

// JobDeletesData reports whether op/params delete user or reference data, matching operations.py.
func JobDeletesData(op string, params map[string]any) bool {
	switch op {
	case RemoveSourceOp, ReferenceRemovalOp, "vep/delete":
		return true
	}
	if boolParam(params, "delete") {
		return true
	}
	return false
}

// CanReview matches can_review() in src/wgsextract_cli/server/analysis_downloads.py.
func CanReview(op string, params map[string]any) bool {
	switch op {
	case "ancestry/admixture":
		return true
	case "health/pgs":
		if strParam(params, "build") == "GRCh38" {
			return true
		}
		if !truthy(params["scoring_file"]) {
			for _, k := range []string{"pgs_id", "pgs_ids", "trait"} {
				if truthy(params[k]) {
					return true
				}
			}
		}
		return false
	case "lineage/mt":
		_, hasTree := params["tree"]
		return !hasTree || params["tree"] == nil || strParam(params, "tree") != ""
	case "lineage/y":
		if params != nil && params["tree_file"] != nil && strParam(params, "tree_file") != "" {
			return false
		}
		_, hasTree := params["tree"]
		return !hasTree || params["tree"] == nil || strParam(params, "tree") != ""
	default:
		return false
	}
}

// DisplayInputs extracts local absolute input paths from job params, matching job_paths.py:display_inputs.
func DisplayInputs(_ string, params map[string]any) *JobInputs {
	if len(params) == 0 {
		return nil
	}
	seen := make(map[string]struct{})
	var paths []string
	for _, field := range displayInputFieldNames {
		raw, ok := params[field]
		if !ok || raw == nil {
			continue
		}
		switch v := raw.(type) {
		case string:
			if isLocalAbsPath(v) {
				norm := filepath.Clean(v)
				if _, dup := seen[norm]; !dup {
					seen[norm] = struct{}{}
					paths = append(paths, norm)
				}
			}
		case []any:
			for _, item := range v {
				if s, ok := item.(string); ok && isLocalAbsPath(s) {
					norm := filepath.Clean(s)
					if _, dup := seen[norm]; !dup {
						seen[norm] = struct{}{}
						paths = append(paths, norm)
					}
				}
			}
		case []string:
			for _, s := range v {
				if isLocalAbsPath(s) {
					norm := filepath.Clean(s)
					if _, dup := seen[norm]; !dup {
						seen[norm] = struct{}{}
						paths = append(paths, norm)
					}
				}
			}
		}
	}
	if len(paths) == 0 {
		return nil
	}
	sampleSelected := false
	for _, f := range sampleSelectorFields {
		if truthy(params[f]) {
			sampleSelected = true
			break
		}
	}
	return &JobInputs{Paths: paths, SampleSelected: sampleSelected}
}

func isLocalAbsPath(p string) bool {
	if p == "" {
		return false
	}
	if strings.HasPrefix(p, "//") || strings.HasPrefix(p, `\\`) {
		return false
	}
	lower := strings.ToLower(p)
	if strings.HasPrefix(lower, "http://") || strings.HasPrefix(lower, "https://") || strings.HasPrefix(lower, "ftp://") {
		return false
	}
	return filepath.IsAbs(p)
}

func recipeSelector(op string, params map[string]any) string {
	if params == nil {
		return ""
	}
	switch op {
	case "reads/extract":
		region := strParam(params, "region")
		if _, ok := readsExtractPresets[region]; ok {
			return region
		}
	case "call/small":
		caller := strParam(params, "caller")
		switch caller {
		case "deepvariant", "clair3", "gatk", "freebayes":
			return caller
		}
		if (caller == "" || caller == "bcftools") && strParam(params, "variants") == "indel" {
			return "indel"
		}
	case "vcf/repair":
		if strParam(params, "source") == "ftdna" {
			return "ftdna"
		}
	case "qc/vcf":
		engine := strParam(params, "engine")
		if engine == "variantqc" || engine == "granite" {
			return engine
		}
	}
	return ""
}

func isYLineageCommand(op string) bool {
	_, ok := yLineageCommands[strings.ReplaceAll(op, "/", " ")]
	return ok
}

func compactResult(result map[string]any, redactRemote bool) map[string]any {
	out := make(map[string]any, len(result))
	for k, v := range result {
		if k == "provenance" || k == "schema" {
			continue
		}
		if isEmptyJSONValue(v) {
			continue
		}
		if redactRemote {
			switch k {
			case "manifest":
				// Local manifest path is desktop-only.
				continue
			case "inputs":
				continue
			case "outputs":
				if redacted := redactRemoteOutputs(v); len(redacted) > 0 {
					out[k] = redacted
				}
				continue
			}
		}
		out[k] = deepCopyAny(v)
	}
	return out
}

func redactRemoteOutputs(raw any) []any {
	list, ok := raw.([]any)
	if !ok {
		return nil
	}
	out := make([]any, 0, len(list))
	for _, item := range list {
		m, ok := item.(map[string]any)
		if !ok {
			continue
		}
		cp := make(map[string]any, len(m))
		for k, v := range m {
			switch k {
			case "path", "canonical_path", "index":
				continue
			default:
				cp[k] = deepCopyAny(v)
			}
		}
		if p, ok := m["path"].(string); ok && p != "" {
			cp["name"] = filepath.Base(p)
		}
		out = append(out, cp)
	}
	return out
}

func isEmptyJSONValue(v any) bool {
	if v == nil {
		return true
	}
	switch t := v.(type) {
	case []any:
		return len(t) == 0
	case map[string]any:
		return len(t) == 0
	}
	return false
}

// Failure advice (exact port of src/wgsextract_cli/server/job_failure.py) ----

var (
	missingToolsRe = regexp.MustCompile(`(?i)Missing required (?:optional )?(?:tool|command)\(s\):\s*([^\r\n.]+)`)
	toolNameRe     = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_+-]{0,40}$`)
	splitToolRe    = regexp.MustCompile(`[\s,]+`)
)

// AdviceFor maps terminal status/error/exit_code/op to plain-language FailureAdvice.
func AdviceFor(status Status, jobErr *JobError, exitCode *int, op string) *FailureAdvice {
	if status == StatusInterrupted {
		return &FailureAdvice{Reason: "interrupted"}
	}
	if status != StatusFailed {
		return nil
	}
	var code, kind, message string
	if jobErr != nil {
		if jobErr.Code != nil {
			code = *jobErr.Code
		}
		kind = jobErr.Kind
		message = jobErr.Message
	}
	lower := strings.ToLower(message)

	if m := missingToolsRe.FindStringSubmatch(message); m != nil {
		parts := splitToolRe.Split(strings.TrimSpace(m[1]), -1)
		seen := make(map[string]struct{})
		var tools []string
		for _, part := range parts {
			if toolNameRe.MatchString(part) {
				if _, dup := seen[part]; !dup {
					seen[part] = struct{}{}
					tools = append(tools, part)
					if len(tools) >= 8 {
						break
					}
				}
			}
		}
		if len(tools) > 0 {
			return &FailureAdvice{Reason: "missing_tool", Tools: tools}
		}
	}
	if code == "missing_dependency" || code == "tool_missing" || kind == "missing_dependency" {
		return &FailureAdvice{Reason: "missing_tool"}
	}
	switch code {
	case "reference_missing", "reference_unconfirmed", "reference_metadata_unavailable", "vep_cache_missing":
		return &FailureAdvice{Reason: "reference_missing"}
	case "reference_mismatch", "assembly_mismatch":
		return &FailureAdvice{Reason: "reference_mismatch"}
	case "input_unavailable", "fastq_input_missing", "missing_input", "alignment_quickcheck_failed", "roh_input_unreadable":
		return &FailureAdvice{Reason: "input_unreadable"}
	}
	for _, phrase := range []string{"input file not found", "input file does not exist", "could not read input", "could not open input"} {
		if strings.Contains(lower, phrase) {
			return &FailureAdvice{Reason: "input_unreadable"}
		}
	}
	if code == "no_y_chromosome" || (op == "lineage/y" && strings.Contains(lower, "no y-chromosome markers")) {
		return &FailureAdvice{Reason: "no_y_markers"}
	}
	if code == "disk_full" || code == "output_disk_full" ||
		strings.Contains(lower, "no space left on device") ||
		strings.Contains(lower, "disk is full") ||
		strings.Contains(lower, "errno 28") ||
		strings.Contains(lower, "not enough space on the disk") {
		return &FailureAdvice{Reason: "disk_full"}
	}
	if (exitCode != nil && *exitCode == -9) || strings.Contains(lower, "worker exited (-9)") || strings.Contains(lower, "sigkill") {
		return &FailureAdvice{Reason: "killed"}
	}
	if strings.Contains(lower, "out of memory") || strings.Contains(lower, "cannot allocate memory") || strings.Contains(lower, "memoryerror") {
		return &FailureAdvice{Reason: "memory"}
	}
	if code == "server_restarted" ||
		strings.Contains(lower, "worker exited (-15)") ||
		strings.Contains(lower, "sigterm") ||
		strings.Contains(lower, "server stopped") ||
		strings.Contains(lower, "shut down or restarted") {
		return &FailureAdvice{Reason: "interrupted"}
	}
	switch code {
	case "network_off", "network_disabled", "job_network_disabled", "download_network_blocked":
		return &FailureAdvice{Reason: "offline"}
	}
	if strings.Contains(lower, "network access is off") || strings.Contains(lower, "network mode is off") || strings.Contains(lower, "network=off") {
		return &FailureAdvice{Reason: "offline"}
	}
	if code == "public_data_missing" {
		return &FailureAdvice{Reason: "public_data"}
	}
	return nil
}

// AdviceLine renders FailureAdvice as a single plain-language log note matching job_failure.py.
func AdviceLine(advice *FailureAdvice) string {
	if advice == nil {
		return ""
	}
	if advice.Reason == "missing_tool" {
		if len(advice.Tools) > 0 {
			return fmt.Sprintf("Missing programs: %s. Install the missing programs in Installed programs, then run again.", strings.Join(advice.Tools, ", "))
		}
		return "A required program is missing. Install the missing programs in Installed programs, then run again."
	}
	switch advice.Reason {
	case "reference_missing":
		return "Reference data is missing. In Reference data, choose what this input needs."
	case "reference_mismatch":
		return "The input and reference do not match. Choose a compatible reference before running again."
	case "input_unreadable":
		return "An input could not be read. Check the file in Library before running again."
	case "no_y_markers":
		return "No Y markers passed checks. Check Y coverage and the reference; this can be expected for an XX sample."
	case "disk_full":
		return "The output or temporary disk is full. Free space or choose another folder before running again."
	case "memory":
		return "The job ran out of memory. Close other jobs or lower the tool's resource settings before running again."
	case "killed":
		return "The worker was killed. Check available memory and other jobs before running again."
	case "interrupted":
		return "The job stopped before finishing. Resume it if available, or run it again."
	case "public_data":
		return "Required public data is missing. Review what needs to be downloaded before running again."
	case "offline":
		return "Network access was off. Review the required download and opt in before running again."
	default:
		return ""
	}
}

// ClosingNotes returns the completion notes appended to a job log when it stops non-ok.
func ClosingNotes(status Status, jobErr *JobError, exitCode *int, op string) []string {
	if jobErr == nil || status == StatusSucceeded {
		return nil
	}
	detail := SanitizeLogLine(jobErr.Message)
	if advice := AdviceFor(status, jobErr, exitCode, op); advice != nil {
		headline := AdviceLine(advice)
		if detail != "" {
			return []string{"Technical details: " + detail, headline}
		}
		return []string{headline}
	}
	if detail != "" {
		return []string{detail}
	}
	return nil
}

// SanitizeLogLine escapes CR and LF characters to keep log headers single-line.
func SanitizeLogLine(value string) string {
	r := strings.NewReplacer("\r", `\r`, "\n", `\n`)
	return r.Replace(value)
}

// Atomic 0600 Persistence ----------------------------------------------------

// WritePrivateJSON atomically writes data as indented JSON with 0600 permissions,
// fsyncing both the temporary file and parent directory.
func WritePrivateJSON(path string, data any) error {
	raw, err := json.MarshalIndent(data, "", " ")
	if err != nil {
		return err
	}
	raw = append(raw, '\n')
	return writeFileAtomically(path, raw, privateFileMode)
}

func writeFileAtomically(target string, data []byte, mode os.FileMode) error {
	dir := filepath.Dir(target)
	if err := os.MkdirAll(dir, privateDirMode); err != nil {
		return err
	}
	var suffix [6]byte
	if _, err := rand.Read(suffix[:]); err != nil {
		return err
	}
	tmp := filepath.Join(dir, fmt.Sprintf(".%s.%d.%s.tmp", filepath.Base(target), os.Getpid(), hex.EncodeToString(suffix[:])))
	f, err := os.OpenFile(tmp, os.O_CREATE|os.O_WRONLY|os.O_TRUNC|os.O_EXCL, mode)
	if err != nil {
		return err
	}
	cleanup := func() {
		_ = os.Remove(tmp)
	}
	if _, err := f.Write(data); err != nil {
		_ = f.Close()
		cleanup()
		return err
	}
	if err := f.Sync(); err != nil {
		_ = f.Close()
		cleanup()
		return err
	}
	if err := f.Close(); err != nil {
		cleanup()
		return err
	}
	if runtime.GOOS != "windows" {
		if err := os.Chmod(tmp, mode); err != nil {
			cleanup()
			return err
		}
	}
	if err := os.Rename(tmp, target); err != nil {
		cleanup()
		return err
	}
	return syncDirectory(dir)
}

func syncDirectory(dir string) error {
	if runtime.GOOS == "windows" {
		return nil
	}
	f, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer f.Close()
	return f.Sync()
}

// SaveRecord atomically writes <dir>/<id>.json (0600) and manages the <id>.rerun sidecar,
// matching save_record() in src/wgsextract_cli/server/job_record.py.
func SaveRecord(directory string, rec *JobRecord) error {
	if rec == nil || rec.ID == "" {
		return errors.New("job record missing ID")
	}
	cp := rec.Clone()
	if cp.Schema == "" {
		cp.Schema = RecordSchema
	}
	if cp.Params == nil {
		cp.Params = map[string]any{}
	}
	recordPath := filepath.Join(directory, cp.ID+".json")
	rerunPath := filepath.Join(directory, cp.ID+".rerun")
	if cp.RerunOf != nil && *cp.RerunOf != "" {
		if err := WritePrivateJSON(rerunPath, map[string]string{"id": *cp.RerunOf}); err != nil {
			return err
		}
	} else {
		_ = os.Remove(rerunPath)
	}
	return WritePrivateJSON(recordPath, cp)
}

// ReadRecord loads a durable <id>.json record (and optional <id>.rerun sidecar),
// refusing symlinks and mismatched IDs, matching read_record() in job_record.py.
func ReadRecord(path string) (*JobRecord, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, fmt.Errorf("job record %s is not a regular file", path)
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var rec JobRecord
	if err := json.Unmarshal(raw, &rec); err != nil {
		return nil, err
	}
	stem := strings.TrimSuffix(filepath.Base(path), ".json")
	if rec.ID == "" || rec.ID != stem {
		return nil, fmt.Errorf("job record ID %q does not match filename %q", rec.ID, stem)
	}
	if rec.Op == "" || rec.Status == "" {
		return nil, fmt.Errorf("job record %q missing required fields", rec.ID)
	}
	if rec.Kind == "" {
		rec.Kind = KindJob
	}
	if rec.Params == nil {
		rec.Params = map[string]any{}
	}
	if rec.Schema == "" {
		rec.Schema = RecordSchema
	}
	if origin := readRerunOrigin(path); origin != "" {
		rec.RerunOf = &origin
	}
	return &rec, nil
}

func readRerunOrigin(recordPath string) string {
	rerunPath := strings.TrimSuffix(recordPath, ".json") + ".rerun"
	info, err := os.Lstat(rerunPath)
	if err != nil || !info.Mode().IsRegular() {
		return ""
	}
	raw, err := os.ReadFile(rerunPath)
	if err != nil {
		return ""
	}
	var body struct {
		ID string `json:"id"`
	}
	if json.Unmarshal(raw, &body) == nil {
		return body.ID
	}
	return ""
}

// Bounded Log Writer & Tail Reader -------------------------------------------

// BoundedLogWriter appends UTF-8 log output to a 0600 file while enforcing a hard byte cap.
// Once the cap is reached, a single truncation note is written and subsequent writes succeed
// as no-ops so a verbose tool never fills disk or aborts the job.
type BoundedLogWriter struct {
	mu        sync.Mutex
	file      *os.File
	written   int64
	maxBytes  int64
	truncated bool
	closed    bool
}

// OpenBoundedLog opens (or creates with 0600 permissions) a bounded log file at path.
func OpenBoundedLog(path string, maxBytes int64) (*BoundedLogWriter, error) {
	if maxBytes <= 0 {
		maxBytes = DefaultMaxLogBytes
	}
	if err := os.MkdirAll(filepath.Dir(path), privateDirMode); err != nil {
		return nil, err
	}
	// Refuse to follow a pre-existing symlink at the log path.
	if info, err := os.Lstat(path); err == nil {
		if !info.Mode().IsRegular() {
			return nil, fmt.Errorf("job log %s is not a regular file", path)
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_APPEND, privateFileMode)
	if err != nil {
		return nil, err
	}
	if runtime.GOOS != "windows" {
		_ = f.Chmod(privateFileMode)
	}
	var existing int64
	if st, serr := f.Stat(); serr == nil {
		existing = st.Size()
	}
	return &BoundedLogWriter{
		file:     f,
		written:  existing,
		maxBytes: maxBytes,
	}, nil
}

// Write appends p up to the configured byte limit.
func (w *BoundedLogWriter) Write(p []byte) (int, error) {
	if len(p) == 0 {
		return 0, nil
	}
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.closed || w.file == nil {
		return len(p), nil
	}
	if w.truncated {
		return len(p), nil
	}
	remaining := w.maxBytes - w.written
	if remaining <= 0 {
		w.writeTruncationMarkerLocked()
		return len(p), nil
	}
	if int64(len(p)) <= remaining {
		n, err := w.file.Write(p)
		w.written += int64(n)
		return len(p), err
	}
	// Write only the prefix that fits without splitting a multi-byte UTF-8 rune, then mark truncated.
	cut := safeUTF8Cut(p, int(remaining))
	if cut > 0 {
		n, err := w.file.Write(p[:cut])
		w.written += int64(n)
		if err != nil {
			return len(p), err
		}
	}
	w.writeTruncationMarkerLocked()
	return len(p), nil
}

// WriteLine writes s terminated with '\n'.
func (w *BoundedLogWriter) WriteLine(s string) {
	if !strings.HasSuffix(s, "\n") {
		s += "\n"
	}
	_, _ = w.Write([]byte(s))
}

// Truncated reports whether the log hit its byte ceiling.
func (w *BoundedLogWriter) Truncated() bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.truncated
}

// Close closes the underlying log file.
func (w *BoundedLogWriter) Close() error {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.closed {
		return nil
	}
	w.closed = true
	if w.file == nil {
		return nil
	}
	err := w.file.Close()
	w.file = nil
	return err
}

func (w *BoundedLogWriter) writeTruncationMarkerLocked() {
	if w.truncated {
		return
	}
	w.truncated = true
	marker := fmt.Sprintf("\n%s WGS Extract: log output truncated at %d bytes.\n", JobTimestamp(time.Now()), w.maxBytes)
	n, _ := w.file.Write([]byte(marker))
	w.written += int64(n)
}

func safeUTF8Cut(b []byte, limit int) int {
	if limit >= len(b) {
		return len(b)
	}
	if limit <= 0 {
		return 0
	}
	cut := limit
	for cut > 0 && cut > limit-utf8.UTFMax && !utf8.RuneStart(b[cut]) {
		cut--
	}
	return cut
}

// AppendLogNote appends a best-effort timestamped closing note to a job log (matching append_log_note).
func AppendLogNote(path string, message string, now time.Time) {
	if info, err := os.Lstat(path); err == nil && !info.Mode().IsRegular() {
		return
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_APPEND, privateFileMode)
	if err != nil {
		return
	}
	defer f.Close()
	_, _ = fmt.Fprintf(f, "%s WGS Extract: %s\n", JobTimestamp(now), message)
}

// AppendCompletionNotes writes all closing notes for rec to path.
func AppendCompletionNotes(path string, rec *JobRecord, now time.Time) {
	for _, note := range ClosingNotes(rec.Status, rec.Error, rec.ExitCode, rec.Op) {
		AppendLogNote(path, note, now)
	}
}

// ReadJobLog reads a bounded tail snapshot of path with UTF-8 normalization,
// matching read_job_log() in src/wgsextract_cli/server/job_logs.py.
func ReadJobLog(path string, tail int, maxBytes int64) ([]byte, bool, error) {
	if tail < 0 || maxBytes < 0 {
		return nil, false, &RequestError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: "tail and max_bytes must be nonnegative integers.",
		}
	}
	info, err := os.Lstat(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, false, nil
		}
		return nil, false, err
	}
	if !info.Mode().IsRegular() {
		return nil, false, &RequestError{
			Status:  http.StatusForbidden,
			Code:    "path_not_allowed",
			Message: "The job log is not a regular saved file.",
		}
	}
	f, err := os.Open(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, false, nil
		}
		return nil, false, err
	}
	defer f.Close()

	size := info.Size()
	if size == 0 {
		return nil, false, nil
	}
	var floor int64
	if maxBytes > 0 && size > maxBytes {
		floor = size - maxBytes
	}
	start := floor
	if tail > 0 {
		start = tailStartOffset(f, size, tail, floor)
	}
	if _, err := f.Seek(start, io.SeekStart); err != nil {
		return nil, false, err
	}
	if start == floor && start > 0 {
		// Skip up to 3 UTF-8 continuation bytes when maxBytes cut mid-rune.
		var one [1]byte
		for i := 0; i < 3; i++ {
			n, rerr := f.Read(one[:])
			if n == 0 || rerr != nil || (one[0]&0xC0) != 0x80 {
				break
			}
			start++
		}
		if _, err := f.Seek(start, io.SeekStart); err != nil {
			return nil, false, err
		}
	}
	if start >= size {
		return nil, start > 0, nil
	}
	raw := make([]byte, size-start)
	n, err := io.ReadFull(f, raw)
	if err != nil && !errors.Is(err, io.ErrUnexpectedEOF) && !errors.Is(err, io.EOF) {
		return nil, false, err
	}
	raw = raw[:n]
	normalized := normalizeLogText(raw)
	return normalized, start > 0, nil
}

func tailStartOffset(f *os.File, size int64, tail int, floor int64) int64 {
	const blockBytes int64 = 64 * 1024
	end := size
	nextStartsWithLF := false
	for end > floor {
		start := end - blockBytes
		if start < floor {
			start = floor
		}
		buf := make([]byte, end-start)
		if _, err := f.ReadAt(buf, start); err != nil && !errors.Is(err, io.EOF) {
			return floor
		}
		scan := buf
		if nextStartsWithLF && len(scan) > 0 && scan[len(scan)-1] == '\r' {
			scan = scan[:len(scan)-1]
		}
		for i := len(scan) - 1; i >= 0; i-- {
			b := scan[i]
			if b != '\n' && b != '\r' {
				continue
			}
			if b == '\n' && i > 0 && scan[i-1] == '\r' {
				// CRLF pair counts as one newline ending after '\n'.
				offset := start + int64(i) + 1
				i--
				if offset < size {
					tail--
					if tail == 0 {
						return offset
					}
				}
				continue
			}
			offset := start + int64(i) + 1
			if offset < size {
				tail--
				if tail == 0 {
					return offset
				}
			}
		}
		nextStartsWithLF = len(buf) > 0 && buf[0] == '\n'
		end = start
	}
	return floor
}

func normalizeLogText(raw []byte) []byte {
	// Replace invalid UTF-8 sequences with U+FFFD and normalize CR/CRLF -> LF.
	s := strings.ToValidUTF8(string(raw), "\uFFFD")
	var out bytes.Buffer
	out.Grow(len(s) + 1)
	for i := 0; i < len(s); i++ {
		if s[i] == '\r' {
			if i+1 < len(s) && s[i+1] == '\n' {
				i++
			}
			out.WriteByte('\n')
		} else {
			out.WriteByte(s[i])
		}
	}
	if out.Len() > 0 && out.Bytes()[out.Len()-1] != '\n' {
		out.WriteByte('\n')
	}
	return out.Bytes()
}

// Helpers --------------------------------------------------------------------

func boolParam(params map[string]any, key string) bool {
	if params == nil {
		return false
	}
	b, _ := params[key].(bool)
	return b
}

func strParam(params map[string]any, key string) string {
	if params == nil {
		return ""
	}
	s, _ := params[key].(string)
	return s
}

func truthy(v any) bool {
	if v == nil {
		return false
	}
	switch t := v.(type) {
	case bool:
		return t
	case string:
		return t != ""
	case int:
		return t != 0
	case int64:
		return t != 0
	case float64:
		return t != 0
	case []any:
		return len(t) > 0
	case []string:
		return len(t) > 0
	case map[string]any:
		return len(t) > 0
	default:
		return true
	}
}

func cloneStringPtr(p *string) *string {
	if p == nil {
		return nil
	}
	v := *p
	return &v
}

func cloneIntPtr(p *int) *int {
	if p == nil {
		return nil
	}
	v := *p
	return &v
}

func cloneBoolPtr(p *bool) *bool {
	if p == nil {
		return nil
	}
	v := *p
	return &v
}

func cloneMap(m map[string]any) map[string]any {
	if m == nil {
		return nil
	}
	out := make(map[string]any, len(m))
	for k, v := range m {
		out[k] = deepCopyAny(v)
	}
	return out
}

func deepCopyAny(v any) any {
	switch t := v.(type) {
	case map[string]any:
		return cloneMap(t)
	case []any:
		cp := make([]any, len(t))
		for i := range t {
			cp[i] = deepCopyAny(t[i])
		}
		return cp
	case []string:
		return append([]string(nil), t...)
	default:
		return t
	}
}
