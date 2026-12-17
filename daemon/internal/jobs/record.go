package jobs

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

var defaultJobsPolicy = policy.Default()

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

	// VerifyConversionOp matches VERIFY in src/wgsextract_cli/api/_specs/_server_bam.py.
	VerifyConversionOp = "bam/verify-conversion"
	// RemoveSourceOp matches REMOVE in src/wgsextract_cli/api/_specs/_server_bam.py.
	RemoveSourceOp = "bam/remove-source"
	// ReferenceRemovalOp matches REFERENCE_REMOVAL in src/wgsextract_cli/server/operations.py.
	ReferenceRemovalOp = "ref/remove"
	// ServerStoppedMessage matches SERVER_STOPPED in src/wgsextract_cli/server/jobs.py.
	ServerStoppedMessage = "Stopped because WGS Extract shut down or restarted before the job finished. Run it again."

	privateFileMode os.FileMode = 0o600
	privateDirMode  os.FileMode = 0o700
	timestampLayout             = "2006-01-02T15:04:05+00:00"
)

// IsGuardedRemovalOrReceiptOp reports whether op requires exclusive removal reservation
// or server-signed conversion-receipt validation not yet implemented in native mode.
func IsGuardedRemovalOrReceiptOp(op string) bool {
	switch op {
	case VerifyConversionOp, RemoveSourceOp, ReferenceRemovalOp:
		return true
	default:
		return false
	}
}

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

// OnlineOnlyDisclosure matches OnlineOnlyDisclosure in src/wgsextract_cli/server/transport.py.
type OnlineOnlyDisclosure struct {
	Files      []string `json:"files"`
	References []string `json:"references"`
	Digest     string   `json:"digest"`
}

// Clone returns a deep copy of d with non-nil Files and References slices.
func (d *OnlineOnlyDisclosure) Clone() *OnlineOnlyDisclosure {
	if d == nil {
		return nil
	}
	files := make([]string, len(d.Files))
	copy(files, d.Files)
	refs := make([]string, len(d.References))
	copy(refs, d.References)
	return &OnlineOnlyDisclosure{
		Files:      files,
		References: refs,
		Digest:     d.Digest,
	}
}

// RequestError represents a structured HTTP-mappable error returned by job operations.
type RequestError struct {
	Status     int
	Code       string
	Message    string
	OnlineOnly *OnlineOnlyDisclosure
}

func (e *RequestError) Error() string {
	if e == nil {
		return ""
	}
	return e.Message
}

// ToPayload returns the wire JSON map matching RequestError.to_dict() / OnlineOnlyRefused.to_dict().
func (e *RequestError) ToPayload() map[string]any {
	if e == nil {
		return map[string]any{
			"error": map[string]any{
				"code":    "internal",
				"message": "Internal server error.",
			},
		}
	}
	code := e.Code
	if code == "" {
		code = "internal"
	}
	payload := map[string]any{
		"error": map[string]any{
			"code":    code,
			"message": e.Message,
		},
	}
	if e.OnlineOnly != nil {
		payload["online_only"] = e.OnlineOnly.Clone()
	}
	return payload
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
	BytesDone      *int64            `json:"bytes_done,omitempty"`
	BytesTotal     *int64            `json:"bytes_total,omitempty"`
	BytesPerSecond *float64          `json:"bytes_per_second,omitempty"`
	EtaS           *float64          `json:"eta_s,omitempty"`
	WorkingCopy    *WorkingCopyUsage `json:"working_copy,omitempty"`
}

func validBytesPerSecond(v *float64) *float64 {
	if v == nil {
		return nil
	}
	f := *v
	if math.IsNaN(f) || math.IsInf(f, 0) || f < 0 {
		return nil
	}
	return &f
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
	cp.BytesPerSecond = validBytesPerSecond(p.BytesPerSecond)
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
		!floatPtrEqual(validBytesPerSecond(p.BytesPerSecond), validBytesPerSecond(other.BytesPerSecond)) ||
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
	BytesDone      *int64            `json:"bytes_done,omitempty"`
	BytesTotal     *int64            `json:"bytes_total,omitempty"`
	BytesPerSecond *float64          `json:"bytes_per_second,omitempty"`
	EtaS           *float64          `json:"eta_s,omitempty"`
	WorkingCopy    *WorkingCopyUsage `json:"working_copy,omitempty"`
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
	cp.BytesPerSecond = validBytesPerSecond(ev.BytesPerSecond)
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
		ev.BytesPerSecond = p.BytesPerSecond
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

	// Internal ordering metadata (unexported; never serialized to public HTTP JSON).
	createdSeq  uint64
	createdNs   int64
	finishedSeq uint64
	finishedNs  int64
}

func (s JobSummary) CreatedSeq() uint64  { return s.createdSeq }
func (s JobSummary) CreatedNs() int64    { return s.createdNs }
func (s JobSummary) FinishedSeq() uint64 { return s.finishedSeq }
func (s JobSummary) FinishedNs() int64   { return s.finishedNs }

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
	RecipeSelector     string             `json:"recipe_selector,omitempty"`

	// Internal ordering metadata (unexported; never serialized to public HTTP JSON).
	createdSeq  uint64
	createdNs   int64
	finishedSeq uint64
	finishedNs  int64
}

func (d JobDetail) CreatedSeq() uint64  { return d.createdSeq }
func (d JobDetail) CreatedNs() int64    { return d.createdNs }
func (d JobDetail) FinishedSeq() uint64 { return d.finishedSeq }
func (d JobDetail) FinishedNs() int64   { return d.finishedNs }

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
	CreatedNs           int64             `json:"created_ns,omitempty"`
	CreatedSeq          uint64            `json:"created_seq,omitempty"`
	Started             *string           `json:"started"`
	StartedNs           int64             `json:"started_ns,omitempty"`
	Finished            *string           `json:"finished"`
	FinishedNs          int64             `json:"finished_ns,omitempty"`
	FinishedSeq         uint64            `json:"finished_seq,omitempty"`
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
	IsolatedOutdir      bool              `json:"isolated_outdir,omitempty"`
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
		ID:          rec.ID,
		Op:          rec.Op,
		Status:      rec.Status,
		Created:     rec.Created,
		createdSeq:  rec.CreatedSeq,
		createdNs:   rec.CreatedNs,
		finishedSeq: rec.FinishedSeq,
		finishedNs:  rec.FinishedNs,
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
		RecipeSelector:     recipeSelector(rec.Op, rec.Params),
		createdSeq:         rec.CreatedSeq,
		createdNs:          rec.CreatedNs,
		finishedSeq:        rec.FinishedSeq,
		finishedNs:         rec.FinishedNs,
	}
	if rec.IsDownload() {
		d.Lane = "download"
		d.ReferenceDownload = rec.ReferenceIdentity.Clone()
	} else if rec.Kind == KindJob {
		if CanReview(rec.Op, rec.Params) {
			d.ReviewDownload = true
		}
		if includeInputs && rec.Done() {
			d.AnalysisKey = AnalysisKey(rec.Op, rec.Params)
		}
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

// RemoteDetail projects rec to a strictly allowlisted JobDetail safe for remote browser sessions.
// Local paths, worker-authored messages, repair hints, reference library paths, inputs,
// analysis keys, and origin.people are never copied into the remote projection.
func (rec *JobRecord) RemoteDetail(queue *JobQueue) JobDetail {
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
		Progress:           redactRemoteProgress(rec.Progress),
		Error:              redactRemoteError(rec.Error),
		BatchMember:        rec.BatchMember,
		Queue:              queue.Clone(),
		Origin:             redactRemoteOrigin(rec.Origin),
		Destructive:        JobDeletesData(rec.Op, rec.Params),
		Failure:            AdviceFor(rec.Status, rec.Error, rec.ExitCode, rec.Op),
		RecipeSelector:     recipeSelector(rec.Op, rec.Params),
		createdSeq:         rec.CreatedSeq,
		createdNs:          rec.CreatedNs,
		finishedSeq:        rec.FinishedSeq,
		finishedNs:         rec.FinishedNs,
	}
	if rec.IsDownload() {
		d.Lane = "download"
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
func (s *JobSnapshot) IsolatedOutdir() bool   { return s.rec.IsolatedOutdir }
func (s *JobSnapshot) CreatedNs() int64       { return s.rec.CreatedNs }
func (s *JobSnapshot) CreatedSeq() uint64     { return s.rec.CreatedSeq }
func (s *JobSnapshot) StartedNs() int64       { return s.rec.StartedNs }
func (s *JobSnapshot) FinishedNs() int64      { return s.rec.FinishedNs }
func (s *JobSnapshot) FinishedSeq() uint64    { return s.rec.FinishedSeq }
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
	rec := s.rec
	if opts.RedactRemote {
		view := JobView{
			ID:          rec.ID,
			Op:          rec.Op,
			Kind:        rec.Kind,
			Status:      rec.Status,
			Created:     rec.Created,
			ExitCode:    cloneIntPtr(rec.ExitCode),
			Error:       redactRemoteError(rec.Error),
			Progress:    redactRemoteProgress(rec.Progress),
			WorkingCopy: rec.WorkingCopy.Clone(),
			BatchMember: rec.BatchMember,
			Queue:       s.queue.Clone(),
			Origin:      redactRemoteOrigin(rec.Origin),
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
		if sel := recipeSelector(rec.Op, rec.Params); sel != "" {
			view.RecipeSelector = sel
		}
		if isYLineageCommand(rec.Op) && boolParam(rec.Params, "force") {
			view.YSexOverride = true
		}
		if rec.Result != nil {
			if redacted := redactRemoteResult(rec.Result); len(redacted) > 0 {
				view.Result = redacted
			}
		}
		return view
	}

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
	if opts.IncludeInvocation && rec.Invocation != nil {
		view.Invocation = rec.Invocation.Clone()
	}
	if opts.IncludeInputs {
		if inputs := DisplayInputs(rec.Op, rec.Params); inputs != nil {
			view.Inputs = inputs
		}
	}
	if rec.Origin != nil {
		origin := rec.Origin.Clone()
		if !opts.IncludeInputs {
			origin.People = nil
		}
		view.Origin = origin
	}

	if opts.Full {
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
			view.Result = compactResult(rec.Result)
		}
	}
	return view
}

// JobTimestamp formats t in UTC RFC3339 seconds matching job_timestamp() in job_record.py.
func JobTimestamp(t time.Time) string {
	return t.UTC().Format(timestampLayout)
}

type orderKey struct {
	seq uint64
	ns  int64
	ts  string
}

func parseOrderTime(ns int64, ts string) (time.Time, bool) {
	if ns != 0 {
		return time.Unix(0, ns).UTC(), true
	}
	if ts == "" {
		return time.Time{}, false
	}
	parsed, err := time.Parse(time.RFC3339Nano, ts)
	if err != nil {
		return time.Time{}, false
	}
	return parsed.UTC(), true
}

// compareOrderKey defines a strict total order on (hasSeq, seq, validTime, parsedTime, rawTS).
// Sequenced records (seq > 0) always sort after legacy unsequenced records (seq == 0) and
// compare strictly by monotonic sequence so wall-clock collisions and backward clock steps
// never scramble ordering. Legacy records lacking sequence fall back to nanosecond/RFC3339 time.
func compareOrderKey(a, b orderKey) int {
	aHasSeq := a.seq > 0
	bHasSeq := b.seq > 0
	if aHasSeq != bHasSeq {
		if !aHasSeq {
			return -1
		}
		return 1
	}
	if aHasSeq && a.seq != b.seq {
		if a.seq < b.seq {
			return -1
		}
		return 1
	}
	at, aValid := parseOrderTime(a.ns, a.ts)
	bt, bValid := parseOrderTime(b.ns, b.ts)
	if aValid != bValid {
		if !aValid {
			return -1
		}
		return 1
	}
	if aValid {
		if cmp := at.Compare(bt); cmp != 0 {
			return cmp
		}
	}
	return strings.Compare(a.ts, b.ts)
}

func compareSummaryCreatedAsc(a, b JobSummary) bool {
	if cmp := compareOrderKey(
		orderKey{seq: a.createdSeq, ns: a.createdNs, ts: a.Created},
		orderKey{seq: b.createdSeq, ns: b.createdNs, ts: b.Created},
	); cmp != 0 {
		return cmp < 0
	}
	return a.ID < b.ID
}

func compareDetailCreatedAsc(a, b JobDetail) bool {
	if cmp := compareOrderKey(
		orderKey{seq: a.createdSeq, ns: a.createdNs, ts: a.Created},
		orderKey{seq: b.createdSeq, ns: b.createdNs, ts: b.Created},
	); cmp != 0 {
		return cmp < 0
	}
	return a.ID < b.ID
}

func compareRecordCreatedAsc(a, b *JobRecord) bool {
	if cmp := compareOrderKey(
		orderKey{seq: a.CreatedSeq, ns: a.CreatedNs, ts: a.Created},
		orderKey{seq: b.CreatedSeq, ns: b.CreatedNs, ts: b.Created},
	); cmp != 0 {
		return cmp < 0
	}
	return a.ID < b.ID
}

// CompareSummaryFinishedDesc reports whether a finished after b, preferring monotonic
// completion sequence and nanosecond timestamps and falling back to RFC3339 timestamps
// then descending ID only for legacy records lacking sequence/nanosecond precision.
func CompareSummaryFinishedDesc(a, b JobSummary) bool {
	if cmp := compareOrderKey(
		orderKey{seq: a.finishedSeq, ns: a.finishedNs, ts: a.Finished},
		orderKey{seq: b.finishedSeq, ns: b.finishedNs, ts: b.Finished},
	); cmp != 0 {
		return cmp > 0
	}
	return a.ID > b.ID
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
		"ref/aadr":                {},
		"ref/alphamissense":       {},
		"ref/ancestry":            {},
		"ref/bootstrap":           {},
		"ref/cadd":                {},
		"ref/clinvar":             {},
		"ref/dbsnp":               {},
		"ref/gene-map":            {},
		"ref/gerp":                {},
		"ref/get":                 {},
		"ref/gnomad-sv":           {},
		"ref/imputation":          {},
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
	if op == "library/examples" {
		if boolParam(params, "test_genome") {
			return boolParam(params, "install")
		}
		return boolParam(params, "download")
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
func DisplayInputs(op string, params map[string]any) *JobInputs {
	if len(params) == 0 {
		return nil
	}
	fastqOutputs := op == "reads/convert" && strParam(params, "to") == "fastq"
	seen := make(map[string]struct{})
	var paths []string
	for _, field := range displayInputFieldNames {
		if fastqOutputs && (field == "r1" || field == "r2") {
			continue
		}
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
	case "reads/convert":
		to := strParam(params, "to")
		switch to {
		case "cram", "bam", "fastq", "ubam":
			return to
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
	case "qc/multiqc":
		if boolParam(params, "metrics_only") {
			return "metrics"
		}
	case "reads/merge":
		if boolParam(params, "merge_lanes") || boolParam(params, "merge_runs") || boolParam(params, "interleave") {
			return "fastq"
		}
	case "reads/align":
		species := strParam(params, "species")
		if species == "dog" || species == "cat" {
			return species
		}
	case "qc/coverage":
		if boolParam(params, "quick") {
			return "quick"
		}
	case "library/examples":
		if boolParam(params, "test_genome") {
			if boolParam(params, "delete") {
				return "test-genome-delete"
			}
			if boolParam(params, "install") {
				return "test-genome-install"
			}
			return "test-genome-status"
		}
		if boolParam(params, "download") {
			return "download"
		}
	case "ref/index":
		if boolParam(params, "dense_sa") {
			return "dense-sa"
		}
	case "ref/check":
		if boolParam(params, "count_ns") {
			return "count-ns"
		}
	}
	return ""
}

func isYLineageCommand(op string) bool {
	_, ok := yLineageCommands[strings.ReplaceAll(op, "/", " ")]
	return ok
}

func compactResult(result map[string]any) map[string]any {
	out := make(map[string]any, len(result))
	for k, v := range result {
		if k == "provenance" || k == "schema" {
			continue
		}
		if isEmptyJSONValue(v) {
			continue
		}
		out[k] = deepCopyAny(v)
	}
	return out
}

// Explicit remote allowlist projections --------------------------------------

func redactRemoteProgress(p *JobProgress) *JobProgress {
	if p == nil {
		return nil
	}
	cp := &JobProgress{
		Stage:         p.Stage,
		FractionScope: p.FractionScope,
		Step:          p.Step,
		StepStatus:    p.StepStatus,
		WorkingCopy:   p.WorkingCopy.Clone(),
	}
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
	cp.BytesPerSecond = validBytesPerSecond(p.BytesPerSecond)
	if p.EtaS != nil {
		v := *p.EtaS
		cp.EtaS = &v
	}
	if cp.Stage == "" && cp.Fraction == nil && cp.FractionScope == "" && cp.Step == "" &&
		cp.StepStatus == "" && cp.BytesDone == nil && cp.BytesTotal == nil &&
		cp.BytesPerSecond == nil && cp.EtaS == nil && cp.WorkingCopy == nil {
		return nil
	}
	return cp
}

func redactRemoteError(e *JobError) *JobError {
	if e == nil {
		return nil
	}
	cp := &JobError{
		Kind:     e.Kind,
		Code:     cloneStringPtr(e.Code),
		RepairOp: e.RepairOp,
	}
	if cp.Kind == "" && cp.Code == nil && cp.RepairOp == "" {
		return nil
	}
	return cp
}

func redactRemoteOrigin(o *JobOrigin) *JobOrigin {
	if o == nil {
		return nil
	}
	return &JobOrigin{
		Surface:  o.Surface,
		Position: cloneIntPtr(o.Position),
		Total:    cloneIntPtr(o.Total),
	}
}

// redactRemoteResult applies a strict field allowlist to result payloads returned to remote
// sessions. Arbitrary worker subtrees (resources, details, metrics, inputs, manifest,
// provenance, schema, artifact.sources, error/warning messages) are never copied.
func redactRemoteResult(result map[string]any) map[string]any {
	if len(result) == 0 {
		return nil
	}
	out := make(map[string]any)
	if v, ok := result["status"].(string); ok && v != "" {
		out["status"] = v
	}
	if v, ok := result["op"].(string); ok && v != "" {
		out["op"] = v
	}
	switch v := result["exit_code"].(type) {
	case float64, int, int64:
		out["exit_code"] = v
	case json.Number:
		if iv, err := v.Int64(); err == nil {
			out["exit_code"] = iv
		} else if fv, err := v.Float64(); err == nil {
			out["exit_code"] = fv
		}
	}
	if rawOutputs, ok := result["outputs"]; ok {
		if outs := redactRemoteOutputs(rawOutputs); len(outs) > 0 {
			out["outputs"] = outs
		}
	}
	if rawWarnings, ok := result["warnings"].([]any); ok {
		var warnings []any
		for _, item := range rawWarnings {
			wm, ok := item.(map[string]any)
			if !ok {
				continue
			}
			safe := make(map[string]any)
			if k, ok := wm["kind"].(string); ok && k != "" {
				safe["kind"] = k
			}
			if c, ok := wm["code"].(string); ok && c != "" {
				safe["code"] = c
			}
			if len(safe) > 0 {
				warnings = append(warnings, safe)
			}
		}
		if len(warnings) > 0 {
			out["warnings"] = warnings
		}
	}
	if rawErr, ok := result["error"].(map[string]any); ok {
		safe := make(map[string]any)
		if k, ok := rawErr["kind"].(string); ok && k != "" {
			safe["kind"] = k
		}
		if c, ok := rawErr["code"].(string); ok && c != "" {
			safe["code"] = c
		}
		if r, ok := rawErr["repair_op"].(string); ok && r != "" {
			safe["repair_op"] = r
		}
		if len(safe) > 0 {
			out["error"] = safe
		}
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
		cp := make(map[string]any)
		if p, ok := m["path"].(string); ok && p != "" {
			cp["name"] = remoteBasename(p)
		} else if n, ok := m["name"].(string); ok && n != "" {
			cp["name"] = remoteBasename(n)
		}
		for _, field := range []string{"kind", "role", "label", "mtime", "fingerprint"} {
			if s, ok := m[field].(string); ok && s != "" {
				cp[field] = s
			}
		}
		if b, ok := m["exists"].(bool); ok {
			cp["exists"] = b
		}
		switch sz := m["size_bytes"].(type) {
		case float64, int, int64:
			cp["size_bytes"] = sz
		case json.Number:
			if iv, err := sz.Int64(); err == nil {
				cp["size_bytes"] = iv
			} else if fv, err := sz.Float64(); err == nil {
				cp["size_bytes"] = fv
			}
		}
		if metrics, ok := m["metrics"].(map[string]any); ok {
			safeMetrics := make(map[string]any)
			if f, ok := metrics["format"].(string); ok && f != "" {
				safeMetrics["format"] = f
			}
			if l, ok := metrics["locus"].(string); ok && l != "" {
				safeMetrics["locus"] = l
			}
			if len(safeMetrics) > 0 {
				cp["metrics"] = safeMetrics
			}
		}
		if artifact, ok := m["artifact"].(map[string]any); ok {
			if retained, ok := artifact["retained"].(bool); ok {
				cp["artifact"] = map[string]any{"retained": retained}
			}
		}
		if len(cp) > 0 {
			out = append(out, cp)
		}
	}
	return out
}

func remoteBasename(raw string) string {
	// Handle both POSIX '/' and Windows '\' separators regardless of host OS.
	idx := strings.LastIndexAny(raw, `/\`)
	if idx >= 0 && idx+1 < len(raw) {
		return raw[idx+1:]
	}
	return filepath.Base(raw)
}

// Desktop analysis_key and guarded reference_download projections ------------

var analysisAttemptOptions = map[string]struct{}{
	"network":              {},
	"download":             {},
	"allow_large_download": {},
	"outdir":               {},
	"tempdir":              {},
	"restart":              {},
	"force_steps":          {},
}

// AnalysisKey computes the deterministic SHA-256 identity of an analysis job's inputs
// and non-attempt options, matching analysis_key() in src/wgsextract_cli/server/job_identity.py.
// Used by the desktop Jobs view to mark earlier failures resolved when a later identical run succeeds.
func AnalysisKey(op string, params map[string]any) string {
	if op == "" || DisplayInputs(op, params) == nil || truthy(params["dry_run"]) {
		return ""
	}
	inputs := make(map[string]any, len(params))
	for k, v := range params {
		if _, skip := analysisAttemptOptions[k]; skip {
			continue
		}
		inputs[k] = v
	}
	encoded, err := json.Marshal([]any{op, inputs})
	if err != nil {
		return ""
	}
	sum := sha256.Sum256(encoded)
	return hex.EncodeToString(sum[:])
}

// PrepareReferenceIdentity resolves and guards rec.ReferenceIdentity for ref/get downloads
// against allowed roots (nil means unrestricted; empty non-nil denies all), matching
// Job.prepare_reference_identity() in src/wgsextract_cli/server/job_record.py.
func (rec *JobRecord) PrepareReferenceIdentity(allowed []string) {
	if rec == nil {
		return
	}
	rec.ReferenceIdentity = nil
	if rec.Op != "ref/get" || !rec.IsDownload() {
		return
	}
	selector, okSel := rec.Params["genome"].(string)
	ref, okRef := rec.Params["ref"].(string)
	if !okSel || !okRef || strings.TrimSpace(selector) == "" || strings.TrimSpace(ref) == "" {
		return
	}
	if strParam(rec.Params, "network") == "off" || truthy(rec.Params["force"]) {
		return
	}
	code := referenceDownloadCode(selector)
	if code == "" {
		return
	}
	absRef, err := filepath.Abs(ref)
	if err != nil {
		return
	}
	resolvedRef, err := resolvePathAllowingMissing(absRef)
	if err != nil || !isPathWithinAllowed(resolvedRef, allowed) {
		return
	}

	library := filepath.Clean(absRef)
	if info, serr := os.Stat(resolvedRef); serr == nil && !info.IsDir() {
		folder := filepath.Dir(library)
		if strings.EqualFold(filepath.Base(folder), "genomes") {
			library = filepath.Dir(folder)
		} else {
			library = folder
		}
	}
	resolvedLib, err := resolvePathAllowingMissing(library)
	if err != nil || !isPathWithinAllowed(resolvedLib, allowed) {
		return
	}
	rec.ReferenceIdentity = &ReferenceDownload{
		Code:    code,
		Library: library,
	}
}

func referenceDownloadCode(selector string) string {
	trimmed := strings.TrimSpace(selector)
	if trimmed == "" {
		return ""
	}
	allDigits := true
	for i := 0; i < len(trimmed); i++ {
		if trimmed[i] < '0' || trimmed[i] > '9' {
			allDigits = false
			break
		}
	}
	if allDigits {
		// Numeric mirror selectors require Python's mirror catalog; skip rather than mislabel.
		return ""
	}
	return trimmed
}

func resolvePathAllowingMissing(p string) (string, error) {
	abs, err := filepath.Abs(p)
	if err != nil {
		return "", err
	}
	abs = filepath.Clean(abs)
	if real, err := filepath.EvalSymlinks(abs); err == nil {
		return filepath.Clean(real), nil
	} else if !errors.Is(err, os.ErrNotExist) {
		return "", err
	}
	cur := abs
	var tail []string
	for {
		parent := filepath.Dir(cur)
		if parent == cur {
			return abs, nil
		}
		tail = append(tail, filepath.Base(cur))
		cur = parent
		if real, err := filepath.EvalSymlinks(cur); err == nil {
			out := filepath.Clean(real)
			for i := len(tail) - 1; i >= 0; i-- {
				out = filepath.Join(out, tail[i])
			}
			return filepath.Clean(out), nil
		} else if !errors.Is(err, os.ErrNotExist) {
			return "", err
		}
	}
}

func isPathWithinAllowed(canonicalPath string, allowed []string) bool {
	if allowed == nil {
		return true
	}
	if len(allowed) == 0 {
		return false
	}
	target := canonicalPath
	if runtime.GOOS == "windows" {
		target = strings.ToLower(target)
	}
	sep := string(os.PathSeparator)
	for _, root := range allowed {
		if strings.TrimSpace(root) == "" {
			continue
		}
		resolvedRoot, err := resolvePathAllowingMissing(root)
		if err != nil {
			continue
		}
		if runtime.GOOS == "windows" {
			resolvedRoot = strings.ToLower(resolvedRoot)
		}
		if target == resolvedRoot {
			return true
		}
		prefix := strings.TrimRight(resolvedRoot, sep) + sep
		if strings.HasPrefix(target, prefix) {
			return true
		}
	}
	return false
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
	case "reference_missing", defaultJobsPolicy.ReferenceUnconfirmedCode(), "reference_metadata_unavailable", "vep_cache_missing":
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
	if code == defaultJobsPolicy.YDnaSexGatePolicy().BlockCode || (op == "lineage/y" && strings.Contains(lower, "no y-chromosome markers")) {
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

// WritePrivateJSON atomically writes data as indented JSON with 0600 permissions inside
// a confined parent directory handle, fsyncing both the temporary file and directory.
func WritePrivateJSON(path string, data any) error {
	root, err := openConfinedJobsRoot(filepath.Dir(path))
	if err != nil {
		return err
	}
	defer root.Close()
	return writePrivateJSONInRoot(root, filepath.Base(path), data)
}

func writePrivateJSONInRoot(root *os.Root, name string, data any) error {
	raw, err := json.MarshalIndent(data, "", " ")
	if err != nil {
		return err
	}
	raw = append(raw, '\n')
	return writeFileAtomicallyInRoot(root, name, raw, privateFileMode)
}

// SaveRecord atomically writes <dir>/<id>.json (0600) and manages the <id>.rerun sidecar,
// matching save_record() in src/wgsextract_cli/server/job_record.py.
func SaveRecord(directory string, rec *JobRecord) error {
	if rec == nil {
		return errors.New("job record is nil")
	}
	if _, err := ValidateJobID(rec.ID); err != nil {
		return err
	}
	root, err := openConfinedJobsRoot(directory)
	if err != nil {
		return err
	}
	defer root.Close()
	return saveRecordInRoot(root, rec)
}

func saveRecordInRoot(root *os.Root, rec *JobRecord) error {
	if rec == nil {
		return errors.New("job record is nil")
	}
	validID, err := ValidateJobID(rec.ID)
	if err != nil {
		return err
	}
	if rec.RerunOf != nil && *rec.RerunOf != "" {
		if _, rerr := ValidateJobID(*rec.RerunOf); rerr != nil {
			return rerr
		}
	}
	cp := rec.Clone()
	cp.ID = validID
	if cp.Schema == "" {
		cp.Schema = RecordSchema
	}
	if cp.Params == nil {
		cp.Params = map[string]any{}
	}
	recordName := cp.ID + ".json"
	rerunName := cp.ID + ".rerun"
	if cp.RerunOf != nil && *cp.RerunOf != "" {
		if err := writePrivateJSONInRoot(root, rerunName, map[string]string{"id": *cp.RerunOf}); err != nil {
			return err
		}
	} else {
		_ = removeInRootIfExists(root, rerunName)
	}
	return writePrivateJSONInRoot(root, recordName, cp)
}

// ReadRecord loads a durable <id>.json record (and optional <id>.rerun sidecar),
// refusing symlinks and mismatched IDs, matching read_record() in job_record.py.
func ReadRecord(path string) (*JobRecord, error) {
	root, err := openConfinedJobsRoot(filepath.Dir(path))
	if err != nil {
		return nil, err
	}
	defer root.Close()
	return readRecordInRoot(root, filepath.Base(path))
}

func readRecordInRoot(root *os.Root, filename string) (*JobRecord, error) {
	if !strings.HasSuffix(filename, ".json") {
		return nil, fmt.Errorf("job record filename %q must end with .json", filename)
	}
	stem := strings.TrimSuffix(filename, ".json")
	if !jobIDPattern.MatchString(stem) || len(stem) > MaxJobIDLength {
		return nil, fmt.Errorf("job record filename %q has invalid job ID", filename)
	}
	raw, err := readRegularInRoot(root, filename)
	if err != nil {
		return nil, err
	}
	var rec JobRecord
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	if err := dec.Decode(&rec); err != nil {
		return nil, err
	}
	var trailing struct{}
	if err := dec.Decode(&trailing); err != io.EOF {
		if err == nil {
			return nil, fmt.Errorf("job record %q contains trailing JSON data", filename)
		}
		return nil, err
	}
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
	if origin := readRerunOriginInRoot(root, stem+".rerun"); origin != "" {
		rec.RerunOf = &origin
	}
	return &rec, nil
}

func readRerunOriginInRoot(root *os.Root, rerunName string) string {
	raw, err := readRegularInRoot(root, rerunName)
	if err != nil {
		return ""
	}
	var body struct {
		ID string `json:"id"`
	}
	if json.Unmarshal(raw, &body) == nil && jobIDPattern.MatchString(body.ID) && len(body.ID) <= MaxJobIDLength {
		return body.ID
	}
	return ""
}

// Bounded Log Writer & Streaming Tail Reader ---------------------------------

// BoundedLogWriter appends UTF-8 log output to a 0600 file while enforcing a hard byte cap.
// Space for the truncation marker is reserved inside maxBytes so total file size never exceeds maxBytes.
type BoundedLogWriter struct {
	mu         sync.Mutex
	file       *os.File
	written    int64
	maxBytes   int64
	contentCap int64
	marker     []byte
	truncated  bool
	closed     bool
}

func formatTruncationMarker(maxBytes int64) []byte {
	return []byte(fmt.Sprintf("\nWGS Extract: log output truncated at %d bytes.\n", maxBytes))
}

// OpenBoundedLog opens (or creates with 0600 permissions) a bounded log file at path,
// refusing symlinks along the jobs directory or log filename.
func OpenBoundedLog(path string, maxBytes int64) (*BoundedLogWriter, error) {
	root, err := openConfinedJobsRoot(filepath.Dir(path))
	if err != nil {
		return nil, err
	}
	defer root.Close()
	return OpenBoundedLogInRoot(root, filepath.Base(path), maxBytes)
}

// OpenBoundedLogInRoot opens (or creates with 0600 permissions) a bounded log file inside root.
func OpenBoundedLogInRoot(root *os.Root, name string, maxBytes int64) (*BoundedLogWriter, error) {
	if maxBytes <= 0 {
		maxBytes = DefaultMaxLogBytes
	}
	f, info, err := openRegularInRoot(root, name, os.O_CREATE|os.O_WRONLY|os.O_APPEND, privateFileMode)
	if err != nil {
		return nil, err
	}
	if runtime.GOOS != "windows" {
		_ = f.Chmod(privateFileMode)
	}
	marker := formatTruncationMarker(maxBytes)
	contentCap := maxBytes - int64(len(marker))
	if contentCap < 0 {
		contentCap = 0
	}
	existing := info.Size()
	return &BoundedLogWriter{
		file:       f,
		written:    existing,
		maxBytes:   maxBytes,
		contentCap: contentCap,
		marker:     marker,
		truncated:  existing >= maxBytes,
	}, nil
}

// Write appends p up to the configured hard byte ceiling (reserving room for the truncation marker).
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
	remaining := w.contentCap - w.written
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
	avail := w.maxBytes - w.written
	if avail <= 0 {
		return
	}
	toWrite := w.marker
	if int64(len(toWrite)) > avail {
		cut := safeUTF8Cut(toWrite, int(avail))
		toWrite = toWrite[:cut]
	}
	if len(toWrite) > 0 {
		n, _ := w.file.Write(toWrite)
		w.written += int64(n)
	}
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

// AppendLogNote appends a best-effort timestamped closing note to a job log respecting DefaultMaxLogBytes.
func AppendLogNote(path string, message string, now time.Time) {
	root, err := openConfinedJobsRoot(filepath.Dir(path))
	if err != nil {
		return
	}
	defer root.Close()
	AppendLogNoteInRoot(root, filepath.Base(path), message, now, DefaultMaxLogBytes)
}

// AppendLogNoteInRoot appends a timestamped closing note through the bounded log cap inside root.
func AppendLogNoteInRoot(root *os.Root, name string, message string, now time.Time, maxBytes int64) {
	bw, err := OpenBoundedLogInRoot(root, name, maxBytes)
	if err != nil {
		return
	}
	defer bw.Close()
	bw.WriteLine(fmt.Sprintf("%s WGS Extract: %s", JobTimestamp(now), message))
}

// AppendCompletionNotes writes all closing notes for rec to path respecting DefaultMaxLogBytes.
func AppendCompletionNotes(path string, rec *JobRecord, now time.Time) {
	root, err := openConfinedJobsRoot(filepath.Dir(path))
	if err != nil {
		return
	}
	defer root.Close()
	AppendCompletionNotesInRoot(root, rec, now, DefaultMaxLogBytes)
}

// AppendCompletionNotesInRoot writes all closing notes for rec through the bounded log cap inside root.
func AppendCompletionNotesInRoot(root *os.Root, rec *JobRecord, now time.Time, maxBytes int64) {
	if rec == nil || rec.ID == "" {
		return
	}
	notes := ClosingNotes(rec.Status, rec.Error, rec.ExitCode, rec.Op)
	if len(notes) == 0 {
		return
	}
	bw, err := OpenBoundedLogInRoot(root, rec.ID+".log", maxBytes)
	if err != nil {
		return
	}
	defer bw.Close()
	ts := JobTimestamp(now)
	for _, note := range notes {
		bw.WriteLine(fmt.Sprintf("%s WGS Extract: %s", ts, note))
	}
}

// OpenJobLogInRoot opens a job's regular log file inside root without following symlinks.
// Returns (nil, nil, nil) if the log file does not yet exist.
func OpenJobLogInRoot(root *os.Root, name string) (*os.File, os.FileInfo, error) {
	f, info, err := openRegularInRoot(root, name, os.O_RDONLY, 0)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil, nil
		}
		return nil, nil, &RequestError{
			Status:  http.StatusForbidden,
			Code:    "path_not_allowed",
			Message: "The job log is not a regular saved file.",
		}
	}
	return f, info, nil
}

const (
	logGenerationAnchorBytes int64 = 256
	logGenerationEmpty             = "v2-empty"
)

// LogStreamMeta describes the file boundary and cursor-bound file-generation identity for a streamed log response.
type LogStreamMeta struct {
	Start      int64
	End        int64
	Size       int64
	Truncated  bool
	Generation string
	Reset      bool
}

type parsedLogGeneration struct {
	fileID       string
	prefixLen    int64
	prefixHash   string
	deliveredEnd int64
	tailHash     string
}

func isLowerHex32(s string) bool {
	if len(s) != 32 {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f')) {
			return false
		}
	}
	return true
}

// computeLogGeneration binds a log cursor token to the file's device/inode identity,
// its leading prefix (up to logGenerationAnchorBytes bytes), the exact deliveredEnd offset,
// and the trailing content window immediately preceding deliveredEnd.
func computeLogGeneration(f *os.File, deliveredEnd int64) (string, error) {
	if f == nil {
		return logGenerationEmpty, nil
	}
	meta, err := confined.FileHandleMeta(f)
	if err != nil {
		return "", err
	}
	if deliveredEnd < 0 {
		deliveredEnd = 0
	}
	if deliveredEnd > meta.Size {
		return "", io.ErrUnexpectedEOF
	}
	prefixLen := deliveredEnd
	if prefixLen > logGenerationAnchorBytes {
		prefixLen = logGenerationAnchorBytes
	}

	fh := sha256.New()
	_, _ = fmt.Fprintf(fh, "wgse-log-gen-v2-file\x00%d:%d", meta.Dev, meta.Ino)
	fileID := hex.EncodeToString(fh.Sum(nil)[:16])

	ph := sha256.New()
	_, _ = fmt.Fprintf(ph, "wgse-log-gen-v2-prefix\x00%d:%d:%d\x00", meta.Dev, meta.Ino, prefixLen)
	if prefixLen > 0 {
		prefix := make([]byte, prefixLen)
		n, rerr := f.ReadAt(prefix, 0)
		if rerr != nil && !errors.Is(rerr, io.EOF) {
			return "", rerr
		}
		if int64(n) < prefixLen {
			return "", io.ErrUnexpectedEOF
		}
		_, _ = ph.Write(prefix[:n])
	}
	prefixHash := hex.EncodeToString(ph.Sum(nil)[:16])

	tailStart := deliveredEnd - logGenerationAnchorBytes
	if tailStart < 0 {
		tailStart = 0
	}
	tailLen := deliveredEnd - tailStart
	th := sha256.New()
	_, _ = fmt.Fprintf(th, "wgse-log-gen-v2-tail\x00%d:%d:%d:%d\x00", meta.Dev, meta.Ino, tailStart, tailLen)
	if tailLen > 0 {
		tail := make([]byte, tailLen)
		n, rerr := f.ReadAt(tail, tailStart)
		if rerr != nil && !errors.Is(rerr, io.EOF) {
			return "", rerr
		}
		if int64(n) < tailLen {
			return "", io.ErrUnexpectedEOF
		}
		_, _ = th.Write(tail[:n])
	}
	tailHash := hex.EncodeToString(th.Sum(nil)[:16])

	return fmt.Sprintf("v2:%s:%d:%s:%d:%s", fileID, prefixLen, prefixHash, deliveredEnd, tailHash), nil
}

func parseLogGeneration(gen string) (parsedLogGeneration, bool) {
	parts := strings.Split(gen, ":")
	if len(parts) != 6 || parts[0] != "v2" {
		return parsedLogGeneration{}, false
	}
	if !isLowerHex32(parts[1]) || !isLowerHex32(parts[3]) || !isLowerHex32(parts[5]) {
		return parsedLogGeneration{}, false
	}
	prefixLen, err := strconv.ParseInt(parts[2], 10, 64)
	if err != nil || prefixLen < 0 || prefixLen > logGenerationAnchorBytes {
		return parsedLogGeneration{}, false
	}
	deliveredEnd, err := strconv.ParseInt(parts[4], 10, 64)
	if err != nil || deliveredEnd < 0 {
		return parsedLogGeneration{}, false
	}
	wantPrefixLen := deliveredEnd
	if wantPrefixLen > logGenerationAnchorBytes {
		wantPrefixLen = logGenerationAnchorBytes
	}
	if prefixLen != wantPrefixLen {
		return parsedLogGeneration{}, false
	}
	return parsedLogGeneration{
		fileID:       parts[1],
		prefixLen:    prefixLen,
		prefixHash:   parts[3],
		deliveredEnd: deliveredEnd,
		tailHash:     parts[5],
	}, true
}

func verifyLogGeneration(f *os.File, from, safeEnd int64, sinceGeneration string) (bool, string) {
	if sinceGeneration == "" {
		return true, ""
	}
	if f == nil {
		return sinceGeneration == logGenerationEmpty, logGenerationEmpty
	}
	parsed, ok := parseLogGeneration(sinceGeneration)
	if !ok {
		return false, ""
	}
	if parsed.deliveredEnd != from {
		return false, ""
	}
	if parsed.deliveredEnd == 0 {
		expected, err := computeLogGeneration(f, 0)
		if err != nil || expected != sinceGeneration {
			return false, ""
		}
		if safeEnd > 0 {
			// File grew from empty to non-empty; reset once so the client receives a content-anchored generation.
			return false, ""
		}
		return true, expected
	}
	if safeEnd < parsed.deliveredEnd {
		return false, ""
	}
	expected, err := computeLogGeneration(f, parsed.deliveredEnd)
	if err != nil || expected != sinceGeneration {
		return false, ""
	}
	return true, expected
}

func safeIncrementalEnd(f *os.File, start, size int64, holdIncomplete bool) int64 {
	if !holdIncomplete || f == nil || size <= start {
		return size
	}
	probeLen := size - start
	if probeLen > utf8.UTFMax {
		probeLen = utf8.UTFMax
	}
	var tail [utf8.UTFMax]byte
	probeStart := size - probeLen
	n, err := f.ReadAt(tail[:probeLen], probeStart)
	if n <= 0 || (err != nil && !errors.Is(err, io.EOF)) {
		return size
	}
	slice := tail[:n]
	if split := trailingIncompleteUTF8Start(slice); split < len(slice) {
		end := probeStart + int64(split)
		if end < start {
			return start
		}
		return end
	}
	if slice[len(slice)-1] == '\r' {
		end := probeStart + int64(len(slice)-1)
		if end < start {
			return start
		}
		return end
	}
	return size
}

func previewSnapshotBounds(f *os.File, size int64, tail int, maxBytes int64, holdIncomplete bool) (int64, int64, error) {
	if size == 0 {
		return 0, 0, nil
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
		return 0, 0, err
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
			return 0, 0, err
		}
	}
	end := safeIncrementalEnd(f, start, size, holdIncomplete)
	if end < start {
		end = start
	}
	return start, end, nil
}

// StreamJobLogInRoot streams a bounded tail snapshot of name inside root directly to dst in
// fixed 64 KiB chunks with incremental UTF-8 and CR/CRLF->LF normalization (never buffering
// the selected range in memory).
func StreamJobLogInRoot(root *os.Root, name string, tail int, maxBytes int64, onHeader func(truncated bool), dst io.Writer) error {
	return StreamJobLogInRootWithSize(root, name, tail, maxBytes, func(truncated bool, _ int64) {
		if onHeader != nil {
			onHeader(truncated)
		}
	}, dst)
}

// StreamJobLogInRootWithSize streams a bounded tail snapshot of name inside root and passes
// both the truncation flag and the exact end byte offset read from the file to onHeader.
func StreamJobLogInRootWithSize(root *os.Root, name string, tail int, maxBytes int64, onHeader func(truncated bool, size int64), dst io.Writer) error {
	if tail < 0 || maxBytes < 0 {
		return &RequestError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: "tail and max_bytes must be nonnegative integers.",
		}
	}
	f, info, err := OpenJobLogInRoot(root, name)
	if err != nil {
		return err
	}
	if f == nil {
		if onHeader != nil {
			onHeader(false, 0)
		}
		return nil
	}
	defer f.Close()

	size := info.Size()
	if size == 0 {
		if onHeader != nil {
			onHeader(false, 0)
		}
		return nil
	}
	start, end, err := previewSnapshotBounds(f, size, tail, maxBytes, false)
	if err != nil {
		return err
	}
	if onHeader != nil {
		onHeader(start > 0, end)
	}
	if start >= end || dst == nil {
		return nil
	}
	return streamNormalizedLog(f, end-start, dst, true)
}

// StreamJobLogPreviewInRoot streams an incremental-safe bounded tail preview of name inside root.
// It never injects a synthetic trailing newline, holds back incomplete trailing UTF-8 bytes and
// a trailing lone CR while active is true, and reports a stable file-generation token in LogStreamMeta.
func StreamJobLogPreviewInRoot(
	root *os.Root,
	name string,
	tail int,
	maxBytes int64,
	active bool,
	onHeader func(LogStreamMeta),
	dst io.Writer,
) error {
	if tail < 0 || maxBytes < 0 {
		return &RequestError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: "tail and max_bytes must be nonnegative integers.",
		}
	}
	f, info, err := OpenJobLogInRoot(root, name)
	if err != nil {
		return err
	}
	if f == nil {
		if onHeader != nil {
			onHeader(LogStreamMeta{Generation: logGenerationEmpty})
		}
		return nil
	}
	defer f.Close()

	size := info.Size()
	start, end, err := previewSnapshotBounds(f, size, tail, maxBytes, active)
	if err != nil {
		return err
	}
	gen, _ := computeLogGeneration(f, end)
	if onHeader != nil {
		onHeader(LogStreamMeta{
			Start:      start,
			End:        end,
			Size:       size,
			Truncated:  start > 0,
			Generation: gen,
		})
	}
	if start >= end || dst == nil {
		return nil
	}
	return streamNormalizedLog(f, end-start, dst, false)
}

// StreamJobLogRangeInRoot streams new normalized UTF-8 log bytes starting at byte offset `from`
// (bounded to at most `maxBytes` of the newest tail if the log grew past `maxBytes`).
// While active is true, incomplete trailing UTF-8 sequences and a trailing lone CR are held back
// so the byte cursor only advances across safe boundaries. When sinceGeneration does not match
// the open file's device/inode identity, prefix anchor, deliveredEnd cursor, and trailing content
// window ending at `from`, it streams a fresh bounded snapshot with Reset=true.
func StreamJobLogRangeInRoot(
	root *os.Root,
	name string,
	from int64,
	tail int,
	maxBytes int64,
	active bool,
	sinceGeneration string,
	onHeader func(LogStreamMeta),
	dst io.Writer,
) error {
	if from < 0 || tail < 0 || maxBytes < 0 {
		return &RequestError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: "offset, tail, and max_bytes must be nonnegative integers.",
		}
	}
	f, info, err := OpenJobLogInRoot(root, name)
	if err != nil {
		return err
	}
	if f == nil {
		matched, gen := verifyLogGeneration(nil, from, 0, sinceGeneration)
		if gen == "" {
			gen = logGenerationEmpty
		}
		if onHeader != nil {
			start := from
			if !matched {
				start = 0
			}
			onHeader(LogStreamMeta{
				Start:      start,
				End:        0,
				Size:       0,
				Generation: gen,
				Reset:      !matched,
			})
		}
		return nil
	}
	defer f.Close()

	size := info.Size()
	safeEnd := safeIncrementalEnd(f, 0, size, active)
	matched, verifiedGen := verifyLogGeneration(f, from, safeEnd, sinceGeneration)
	if !matched {
		start, end, berr := previewSnapshotBounds(f, size, tail, maxBytes, active)
		if berr != nil {
			return berr
		}
		resetGen, _ := computeLogGeneration(f, end)
		if onHeader != nil {
			onHeader(LogStreamMeta{
				Start:      start,
				End:        end,
				Size:       size,
				Truncated:  start > 0,
				Generation: resetGen,
				Reset:      true,
			})
		}
		if start >= end || dst == nil {
			return nil
		}
		return streamNormalizedLog(f, end-start, dst, false)
	}

	if from > size {
		gen, _ := computeLogGeneration(f, safeEnd)
		if onHeader != nil {
			onHeader(LogStreamMeta{
				Start:      from,
				End:        safeEnd,
				Size:       size,
				Generation: gen,
			})
		}
		return nil
	}
	end := safeIncrementalEnd(f, from, size, active)
	if from >= end {
		gen := verifiedGen
		if gen == "" {
			gen, _ = computeLogGeneration(f, end)
		}
		if onHeader != nil {
			onHeader(LogStreamMeta{
				Start:      from,
				End:        end,
				Size:       size,
				Generation: gen,
			})
		}
		return nil
	}
	start := from
	jumped := false
	if maxBytes > 0 && end-start > maxBytes {
		start = end - maxBytes
		jumped = true
	}
	if _, err := f.Seek(start, io.SeekStart); err != nil {
		return err
	}
	if jumped && start > 0 {
		var one [1]byte
		for i := 0; i < 3; i++ {
			n, rerr := f.Read(one[:])
			if n == 0 || rerr != nil || (one[0]&0xC0) != 0x80 {
				break
			}
			start++
		}
		if _, err := f.Seek(start, io.SeekStart); err != nil {
			return err
		}
	}
	if start >= end {
		gen := verifiedGen
		if gen == "" {
			gen, _ = computeLogGeneration(f, from)
		}
		if onHeader != nil {
			onHeader(LogStreamMeta{
				Start:      from,
				End:        from,
				Size:       size,
				Generation: gen,
			})
		}
		return nil
	}
	nextGen, _ := computeLogGeneration(f, end)
	if onHeader != nil {
		onHeader(LogStreamMeta{
			Start:      start,
			End:        end,
			Size:       size,
			Truncated:  jumped,
			Generation: nextGen,
		})
	}
	if dst == nil {
		return nil
	}
	return streamNormalizedLog(f, end-start, dst, false)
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
	root, err := openConfinedJobsRoot(filepath.Dir(path))
	if err != nil {
		return nil, false, err
	}
	defer root.Close()
	var buf bytes.Buffer
	var truncated bool
	err = StreamJobLogInRoot(root, filepath.Base(path), tail, maxBytes, func(t bool) {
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

func streamNormalizedLog(r io.Reader, remaining int64, dst io.Writer, ensureTrailingLF bool) error {
	const chunkSize = 64 * 1024
	buf := make([]byte, chunkSize)
	var (
		carry     []byte
		outBuf    bytes.Buffer
		pendingCR bool
		wroteAny  bool
		endedLF   bool
	)

	emitText := func(raw []byte) error {
		if len(raw) == 0 {
			return nil
		}
		s := strings.ToValidUTF8(string(raw), "\uFFFD")
		outBuf.Reset()
		outBuf.Grow(len(s))
		for i := 0; i < len(s); i++ {
			b := s[i]
			if pendingCR {
				pendingCR = false
				if b == '\n' {
					continue
				}
			}
			if b == '\r' {
				outBuf.WriteByte('\n')
				pendingCR = true
				wroteAny = true
				endedLF = true
			} else {
				outBuf.WriteByte(b)
				wroteAny = true
				endedLF = b == '\n'
			}
		}
		if outBuf.Len() > 0 {
			_, err := dst.Write(outBuf.Bytes())
			return err
		}
		return nil
	}

	for remaining > 0 {
		toRead := int64(len(buf))
		if remaining < toRead {
			toRead = remaining
		}
		n, rerr := r.Read(buf[:toRead])
		if n > 0 {
			remaining -= int64(n)
			var data []byte
			if len(carry) > 0 {
				data = make([]byte, len(carry)+n)
				copy(data, carry)
				copy(data[len(carry):], buf[:n])
				carry = carry[:0]
			} else {
				data = buf[:n]
			}
			// Preserve incomplete trailing multi-byte UTF-8 rune across chunk boundary.
			if remaining > 0 && rerr == nil {
				split := trailingIncompleteUTF8Start(data)
				if split < len(data) {
					carry = append(carry[:0], data[split:]...)
					data = data[:split]
				}
			}
			if err := emitText(data); err != nil {
				return err
			}
		}
		if rerr != nil {
			if errors.Is(rerr, io.EOF) {
				break
			}
			return rerr
		}
	}
	if len(carry) > 0 {
		if err := emitText(carry); err != nil {
			return err
		}
	}
	if ensureTrailingLF && wroteAny && !endedLF {
		if _, err := dst.Write([]byte{'\n'}); err != nil {
			return err
		}
	}
	return nil
}

func trailingIncompleteUTF8Start(data []byte) int {
	n := len(data)
	if n == 0 {
		return 0
	}
	// Find the last rune start within the final utf8.UTFMax-1 bytes.
	limit := n - (utf8.UTFMax - 1)
	if limit < 0 {
		limit = 0
	}
	for i := n - 1; i >= limit; i-- {
		b := data[i]
		if b < 0x80 {
			return n
		}
		if utf8.RuneStart(b) {
			rem := data[i:]
			if utf8.FullRune(rem) {
				return n
			}
			// Verify lead byte expects more bytes than rem currently has.
			expected := 0
			switch {
			case b&0xE0 == 0xC0:
				expected = 2
			case b&0xF0 == 0xE0:
				expected = 3
			case b&0xF8 == 0xF0:
				expected = 4
			}
			if expected > len(rem) {
				return i
			}
			return n
		}
	}
	return n
}

func tailStartOffset(f *os.File, size int64, tail int, floor int64) int64 {
	const blockBytes int64 = 64 * 1024
	buf := make([]byte, blockBytes)
	end := size
	nextStartsWithLF := false
	for end > floor {
		start := end - blockBytes
		if start < floor {
			start = floor
		}
		chunk := buf[:end-start]
		if _, err := f.ReadAt(chunk, start); err != nil && !errors.Is(err, io.EOF) {
			return floor
		}
		scan := chunk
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
		nextStartsWithLF = len(chunk) > 0 && chunk[0] == '\n'
		end = start
	}
	return floor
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
