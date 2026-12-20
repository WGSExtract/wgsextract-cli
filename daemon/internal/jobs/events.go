package jobs

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	// DefaultSSEKeepalive is the interval between SSE keepalive comments.
	DefaultSSEKeepalive = 15 * time.Second
	// DefaultSSEWriteTimeout bounds individual SSE chunk writes so stalled clients cannot hang handlers.
	DefaultSSEWriteTimeout = 5 * time.Second
	// DefaultSubscriberBuffer bounds per-subscriber channel capacity before slow-client disconnect.
	DefaultSubscriberBuffer = 64
)

// GlobalEventRemoved is the global SSE event type sent when a job leaves the job list.
const GlobalEventRemoved = "removed"

// GlobalJobEvent is a job-lifecycle/progress update broadcast on the global job SSE stream.
type GlobalJobEvent struct {
	Seq      int64        `json:"seq"`
	JobID    string       `json:"job_id"`
	Op       string       `json:"op"`
	Type     string       `json:"type"`
	Time     string       `json:"time"`
	Status   Status       `json:"status,omitempty"`
	Progress *JobProgress `json:"progress,omitempty"`
	Error    *JobError    `json:"error,omitempty"`
}

// Clone returns a deep copy of ev.
func (ev GlobalJobEvent) Clone() GlobalJobEvent {
	cp := ev
	cp.Progress = ev.Progress.Clone()
	cp.Error = ev.Error.Clone()
	return cp
}

// EventHubOptions configures an EventHub.
type EventHubOptions struct {
	MaxHistoryPerJob int
	SubscriberBuffer int
}

type jobEventState struct {
	lastSeq int64
	events  []JobEvent
	closed  bool
	subs    map[uint64]*JobSubscription
}

// EventHub is a concurrency-safe fan-out hub for per-job and global job SSE streams.
// Publish is strictly non-blocking: slow subscribers whose bounded buffer fills are
// disconnected cleanly so they can never deadlock or stall the JobManager.
type EventHub struct {
	maxHistory int
	subBuffer  int

	mu         sync.Mutex
	closed     bool
	nextSubID  uint64
	globalSeq  int64
	jobs       map[string]*jobEventState
	globalSubs map[uint64]*GlobalSubscription
}

// NewEventHub creates an EventHub with safe defaults.
func NewEventHub(opts EventHubOptions) *EventHub {
	maxHist := opts.MaxHistoryPerJob
	if maxHist <= 0 {
		maxHist = MaxJobEvents
	}
	subBuf := opts.SubscriberBuffer
	if subBuf <= 0 {
		subBuf = DefaultSubscriberBuffer
	}
	return &EventHub{
		maxHistory: maxHist,
		subBuffer:  subBuf,
		jobs:       make(map[string]*jobEventState),
		globalSubs: make(map[uint64]*GlobalSubscription),
	}
}

// Publish records ev in jobID's ring buffer and fans it out to all per-job and global
// subscribers without ever blocking. Returns the published event with its assigned Seq.
func (h *EventHub) Publish(jobID, op string, ev JobEvent, errRec *JobError) JobEvent {
	h.mu.Lock()
	defer h.mu.Unlock()

	st, ok := h.jobs[jobID]
	if !ok {
		st = &jobEventState{
			subs: make(map[uint64]*JobSubscription),
		}
		h.jobs[jobID] = st
	}
	st.lastSeq++
	ev.Seq = st.lastSeq
	if ev.Time == "" {
		ev.Time = JobTimestamp(time.Now())
	}
	stored := ev.Clone()
	if len(st.events) >= h.maxHistory {
		copy(st.events, st.events[1:])
		st.events[len(st.events)-1] = stored
	} else {
		st.events = append(st.events, stored)
	}

	terminal := ev.Type == "status" && ev.Status.IsFinished()
	if terminal {
		st.closed = true
	}

	for id, sub := range st.subs {
		select {
		case sub.ch <- stored.Clone():
			if terminal {
				delete(st.subs, id)
				sub.closeChannel()
			}
		default:
			// Slow subscriber: disconnect cleanly without blocking the manager.
			sub.overflowed.Store(true)
			delete(st.subs, id)
			sub.closeChannel()
		}
	}

	h.globalSeq++
	globalEv := GlobalJobEvent{
		Seq:    h.globalSeq,
		JobID:  jobID,
		Op:     op,
		Type:   stored.Type,
		Time:   stored.Time,
		Status: stored.Status,
	}
	if stored.Type == "progress" {
		globalEv.Progress = &JobProgress{
			Stage:          stored.Stage,
			Message:        stored.Message,
			Fraction:       stored.Fraction,
			FractionScope:  stored.FractionScope,
			Step:           stored.Step,
			StepStatus:     stored.StepStatus,
			BytesDone:      stored.BytesDone,
			BytesTotal:     stored.BytesTotal,
			BytesPerSecond: validBytesPerSecond(stored.BytesPerSecond),
			EtaS:           stored.EtaS,
			WorkingCopy:    stored.WorkingCopy.Clone(),
		}
	}
	if errRec != nil {
		globalEv.Error = errRec.Clone()
	}

	for id, sub := range h.globalSubs {
		select {
		case sub.ch <- globalEv.Clone():
		default:
			sub.overflowed.Store(true)
			delete(h.globalSubs, id)
			sub.closeChannel()
		}
	}

	return stored
}

// ForgetJob removes cached event history for a deleted/evicted job and closes any remaining watchers.
func (h *EventHub) ForgetJob(jobID string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	st, ok := h.jobs[jobID]
	if !ok {
		return
	}
	for id, sub := range st.subs {
		delete(st.subs, id)
		sub.closeChannel()
	}
	delete(h.jobs, jobID)
}

// PublishRemoved tells global subscribers that jobID left the job list, so clients that
// rely on the global stream instead of polling stop showing it.
func (h *EventHub) PublishRemoved(jobID string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.closed {
		return
	}
	h.globalSeq++
	ev := GlobalJobEvent{
		Seq:   h.globalSeq,
		JobID: jobID,
		Type:  GlobalEventRemoved,
		Time:  JobTimestamp(time.Now()),
	}
	for id, sub := range h.globalSubs {
		select {
		case sub.ch <- ev:
		default:
			sub.overflowed.Store(true)
			delete(h.globalSubs, id)
			sub.closeChannel()
		}
	}
}

// JobSubscriberCount returns the active subscriber count for jobID (useful for diagnostics/tests).
func (h *EventHub) JobSubscriberCount(jobID string) int {
	h.mu.Lock()
	defer h.mu.Unlock()
	if st, ok := h.jobs[jobID]; ok {
		return len(st.subs)
	}
	return 0
}

// GlobalSubscriberCount returns the active global subscriber count.
func (h *EventHub) GlobalSubscriberCount() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.globalSubs)
}

// TrackedJobCount returns the number of jobs currently holding ring buffers in the hub.
func (h *EventHub) TrackedJobCount() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.jobs)
}

// Close closes all active per-job and global subscribers immediately.
func (h *EventHub) Close() {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.closed {
		return
	}
	h.closed = true
	for _, st := range h.jobs {
		for id, sub := range st.subs {
			delete(st.subs, id)
			sub.closeChannel()
		}
	}
	for id, sub := range h.globalSubs {
		delete(h.globalSubs, id)
		sub.closeChannel()
	}
}

// JobSubscription receives replayed and live events for a single job.
type JobSubscription struct {
	hub        *EventHub
	jobID      string
	id         uint64
	replay     []JobEvent
	ch         chan JobEvent
	closeOnce  sync.Once
	overflowed atomic.Bool
}

func (s *JobSubscription) closeChannel() {
	s.closeOnce.Do(func() {
		close(s.ch)
	})
}

// Overflowed reports whether this subscription was disconnected because its buffer filled.
func (s *JobSubscription) Overflowed() bool {
	return s.overflowed.Load()
}

// Replay returns a copy of the initial replay events captured at subscribe time.
func (s *JobSubscription) Replay() []JobEvent {
	out := make([]JobEvent, len(s.replay))
	for i := range s.replay {
		out[i] = s.replay[i].Clone()
	}
	return out
}

// Events returns the live event channel (closed on terminal event, overflow, hub close, or unsubscribe).
func (s *JobSubscription) Events() <-chan JobEvent {
	return s.ch
}

// Unsubscribe detaches this subscriber from the hub and closes its channel. Safe to call repeatedly.
func (s *JobSubscription) Unsubscribe() {
	if s == nil || s.hub == nil {
		return
	}
	s.hub.mu.Lock()
	if st, ok := s.hub.jobs[s.jobID]; ok {
		delete(st.subs, s.id)
	}
	s.closeChannel()
	s.hub.mu.Unlock()
}

// SubscribeJob subscribes to jobID's events strictly after afterSeq (Last-Event-ID).
// If currentState is provided and no buffered events match (for example a persisted historical job
// loaded after restart), currentState is replayed accurately matching Job.events_after().
func (h *EventHub) SubscribeJob(jobID string, afterSeq int64, currentState *JobEvent) *JobSubscription {
	h.mu.Lock()
	defer h.mu.Unlock()

	var replay []JobEvent
	st := h.jobs[jobID]
	alreadyClosed := h.closed

	if st != nil {
		for _, ev := range st.events {
			if ev.Seq > afterSeq {
				replay = append(replay, ev.Clone())
			}
		}
		if st.closed {
			alreadyClosed = true
		}
	}

	if len(replay) == 0 && currentState != nil {
		if currentState.Status.IsFinished() {
			seq := afterSeq + 1
			if seq < 1 {
				seq = 1
			}
			synth := currentState.Clone()
			synth.Seq = seq
			if synth.Type == "" {
				synth.Type = "status"
			}
			replay = append(replay, synth)
			alreadyClosed = true
		} else if afterSeq == 0 {
			synth := currentState.Clone()
			if synth.Seq <= 0 {
				synth.Seq = 1
			}
			if synth.Type == "" {
				synth.Type = "status"
			}
			replay = append(replay, synth)
		}
	} else if currentState != nil && currentState.Status.IsFinished() {
		alreadyClosed = true
	}

	ch := make(chan JobEvent, h.subBuffer)
	sub := &JobSubscription{
		hub:    h,
		jobID:  jobID,
		replay: replay,
		ch:     ch,
	}
	if alreadyClosed {
		sub.closeChannel()
		return sub
	}

	if st == nil {
		st = &jobEventState{
			subs: make(map[uint64]*JobSubscription),
		}
		h.jobs[jobID] = st
	}
	h.nextSubID++
	sub.id = h.nextSubID
	st.subs[sub.id] = sub
	return sub
}

// GlobalSubscription receives replayed initial job states and live GlobalJobEvent updates.
type GlobalSubscription struct {
	hub        *EventHub
	id         uint64
	replay     []GlobalJobEvent
	ch         chan GlobalJobEvent
	closeOnce  sync.Once
	overflowed atomic.Bool
}

func (s *GlobalSubscription) closeChannel() {
	s.closeOnce.Do(func() {
		close(s.ch)
	})
}

// Overflowed reports whether this subscription was disconnected due to a full channel.
func (s *GlobalSubscription) Overflowed() bool {
	return s.overflowed.Load()
}

// Replay returns the initial snapshot replay events captured at subscribe time.
func (s *GlobalSubscription) Replay() []GlobalJobEvent {
	out := make([]GlobalJobEvent, len(s.replay))
	for i := range s.replay {
		out[i] = s.replay[i].Clone()
	}
	return out
}

// Events returns the live channel of GlobalJobEvent frames.
func (s *GlobalSubscription) Events() <-chan GlobalJobEvent {
	return s.ch
}

// Unsubscribe detaches this subscriber from the hub. Safe to call repeatedly.
func (s *GlobalSubscription) Unsubscribe() {
	if s == nil || s.hub == nil {
		return
	}
	s.hub.mu.Lock()
	delete(s.hub.globalSubs, s.id)
	s.closeChannel()
	s.hub.mu.Unlock()
}

// SubscribeGlobal subscribes to live job lifecycle/progress events across all jobs,
// optionally preceded by replay snapshots of current jobs.
func (h *EventHub) SubscribeGlobal(replay []GlobalJobEvent) *GlobalSubscription {
	h.mu.Lock()
	defer h.mu.Unlock()

	cpReplay := make([]GlobalJobEvent, len(replay))
	for i := range replay {
		cpReplay[i] = replay[i].Clone()
	}

	sub := &GlobalSubscription{
		hub:    h,
		replay: cpReplay,
		ch:     make(chan GlobalJobEvent, h.subBuffer),
	}
	if h.closed {
		sub.closeChannel()
		return sub
	}
	h.nextSubID++
	sub.id = h.nextSubID
	h.globalSubs[sub.id] = sub
	return sub
}

// SSE HTTP Streaming ---------------------------------------------------------

// SSEOptions configures SSE heartbeat keepalive interval, per-write deadlines,
// and whether payloads must use the strict remote allowlist.
type SSEOptions struct {
	Keepalive    time.Duration
	WriteTimeout time.Duration
	RedactRemote bool
}

func redactRemoteJobEvent(ev JobEvent) JobEvent {
	out := JobEvent{
		Seq:           ev.Seq,
		Type:          ev.Type,
		Time:          ev.Time,
		Status:        ev.Status,
		Stage:         ev.Stage,
		FractionScope: ev.FractionScope,
		Step:          ev.Step,
		StepStatus:    ev.StepStatus,
		WorkingCopy:   ev.WorkingCopy.Clone(),
	}
	if ev.Fraction != nil {
		v := *ev.Fraction
		out.Fraction = &v
	}
	if ev.BytesDone != nil {
		v := *ev.BytesDone
		out.BytesDone = &v
	}
	if ev.BytesTotal != nil {
		v := *ev.BytesTotal
		out.BytesTotal = &v
	}
	out.BytesPerSecond = validBytesPerSecond(ev.BytesPerSecond)
	if ev.EtaS != nil {
		v := *ev.EtaS
		out.EtaS = &v
	}
	return out
}

func redactRemoteGlobalJobEvent(ev GlobalJobEvent) GlobalJobEvent {
	return GlobalJobEvent{
		Seq:      ev.Seq,
		JobID:    ev.JobID,
		Op:       ev.Op,
		Type:     ev.Type,
		Time:     ev.Time,
		Status:   ev.Status,
		Progress: redactRemoteProgress(ev.Progress),
		Error:    redactRemoteError(ev.Error),
	}
}

func normalizeSSEOptions(opts SSEOptions) SSEOptions {
	if opts.Keepalive <= 0 {
		opts.Keepalive = DefaultSSEKeepalive
	}
	if opts.WriteTimeout <= 0 {
		opts.WriteTimeout = DefaultSSEWriteTimeout
	}
	return opts
}

// WriteJobSSE streams a JobSubscription as HTTP text/event-stream.
// Never holds any workspace lock; exits immediately on terminal status, ctx cancel (client disconnect
// or remote session revocation), slow-client overflow, or write error.
func WriteJobSSE(ctx context.Context, w http.ResponseWriter, sub *JobSubscription, opts SSEOptions) error {
	if sub == nil {
		return nil
	}
	defer sub.Unsubscribe()
	opts = normalizeSSEOptions(opts)

	rc := http.NewResponseController(w)
	flusher, _ := w.(http.Flusher)

	stopCancel := context.AfterFunc(ctx, func() {
		_ = rc.SetWriteDeadline(time.Now())
	})
	defer stopCancel()

	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Accel-Buffering", "no")
	_ = rc.SetWriteDeadline(time.Now().Add(opts.WriteTimeout))
	w.WriteHeader(http.StatusOK)
	if flusher != nil {
		flusher.Flush()
	}

	writeFrame := func(ev JobEvent) error {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		payload := ev
		if opts.RedactRemote {
			payload = redactRemoteJobEvent(ev)
		}
		_ = rc.SetWriteDeadline(time.Now().Add(opts.WriteTimeout))
		if err := writeSSEEvent(w, payload.Seq, payload.Type, payload); err != nil {
			return err
		}
		if flusher != nil {
			flusher.Flush()
		}
		return nil
	}

	var lastSent int64
	for _, ev := range sub.replay {
		if err := writeFrame(ev); err != nil {
			return err
		}
		lastSent = ev.Seq
		if ev.Type == "status" && ev.Status.IsFinished() {
			return nil
		}
	}

	ticker := time.NewTicker(opts.Keepalive)
	defer ticker.Stop()

	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case ev, ok := <-sub.ch:
			if !ok {
				return nil
			}
			if ev.Seq <= lastSent {
				continue
			}
			if err := writeFrame(ev); err != nil {
				return err
			}
			lastSent = ev.Seq
			if ev.Type == "status" && ev.Status.IsFinished() {
				return nil
			}
		case <-ticker.C:
			if ctx.Err() != nil {
				return ctx.Err()
			}
			_ = rc.SetWriteDeadline(time.Now().Add(opts.WriteTimeout))
			if _, err := w.Write([]byte(": keepalive\n\n")); err != nil {
				return err
			}
			if flusher != nil {
				flusher.Flush()
			}
		}
	}
}

// WriteGlobalSSE streams a GlobalSubscription as HTTP text/event-stream with replay and keepalives.
func WriteGlobalSSE(ctx context.Context, w http.ResponseWriter, sub *GlobalSubscription, opts SSEOptions) error {
	if sub == nil {
		return nil
	}
	defer sub.Unsubscribe()
	opts = normalizeSSEOptions(opts)

	rc := http.NewResponseController(w)
	flusher, _ := w.(http.Flusher)

	stopCancel := context.AfterFunc(ctx, func() {
		_ = rc.SetWriteDeadline(time.Now())
	})
	defer stopCancel()

	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Accel-Buffering", "no")
	_ = rc.SetWriteDeadline(time.Now().Add(opts.WriteTimeout))
	w.WriteHeader(http.StatusOK)
	if flusher != nil {
		flusher.Flush()
	}

	writeFrame := func(ev GlobalJobEvent) error {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		payload := ev
		if opts.RedactRemote {
			payload = redactRemoteGlobalJobEvent(ev)
		}
		_ = rc.SetWriteDeadline(time.Now().Add(opts.WriteTimeout))
		if err := writeSSEEvent(w, payload.Seq, payload.Type, payload); err != nil {
			return err
		}
		if flusher != nil {
			flusher.Flush()
		}
		return nil
	}

	for _, ev := range sub.replay {
		if err := writeFrame(ev); err != nil {
			return err
		}
	}

	ticker := time.NewTicker(opts.Keepalive)
	defer ticker.Stop()

	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case ev, ok := <-sub.ch:
			if !ok {
				return nil
			}
			if err := writeFrame(ev); err != nil {
				return err
			}
		case <-ticker.C:
			if ctx.Err() != nil {
				return ctx.Err()
			}
			_ = rc.SetWriteDeadline(time.Now().Add(opts.WriteTimeout))
			if _, err := w.Write([]byte(": keepalive\n\n")); err != nil {
				return err
			}
			if flusher != nil {
				flusher.Flush()
			}
		}
	}
}

func writeSSEEvent(w http.ResponseWriter, seq int64, eventType string, payload any) error {
	data, err := json.Marshal(payload)
	if err != nil {
		return err
	}
	safeType := strings.NewReplacer("\r", "", "\n", "").Replace(eventType)
	if safeType == "" {
		safeType = "message"
	}
	if seq > 0 {
		if _, err := fmt.Fprintf(w, "id: %d\n", seq); err != nil {
			return err
		}
	}
	_, err = fmt.Fprintf(w, "event: %s\ndata: %s\n\n", safeType, data)
	return err
}
