package jobs

import (
	"encoding/json"
	"math"
	"testing"
)

func TestWorkerLineBytesPerSecondPassThroughAndSanitization(t *testing.T) {
	t.Run("valid speed passes through", func(t *testing.T) {
		line := []byte(`{"event":"progress","stage":"download","step":"download:hs38.fa.gz","bytes_done":1048576,"bytes_total":10485760,"bytes_per_second":42300000.5,"eta_s":0.22}`)
		ev, ok := ParseWorkerLine(line)
		if !ok || ev.Event != "progress" || ev.Progress == nil {
			t.Fatalf("expected progress event, got ok=%v ev=%+v", ok, ev)
		}
		if ev.Progress.BytesPerSecond == nil || *ev.Progress.BytesPerSecond != 42300000.5 {
			t.Fatalf("expected bytes_per_second=42300000.5, got %v", ev.Progress.BytesPerSecond)
		}
		raw, err := json.Marshal(ev.Progress)
		if err != nil {
			t.Fatalf("marshal failed: %v", err)
		}
		var decoded map[string]any
		if err := json.Unmarshal(raw, &decoded); err != nil {
			t.Fatalf("unmarshal failed: %v", err)
		}
		if decoded["bytes_per_second"] != 42300000.5 {
			t.Fatalf("expected serialized bytes_per_second=42300000.5, got %v", decoded["bytes_per_second"])
		}
	})

	t.Run("negative speed is dropped while preserving byte counts", func(t *testing.T) {
		line := []byte(`{"event":"progress","stage":"download","bytes_done":512,"bytes_total":1024,"bytes_per_second":-12.5}`)
		ev, ok := ParseWorkerLine(line)
		if !ok || ev.Progress == nil {
			t.Fatalf("expected progress event, got ok=%v ev=%+v", ok, ev)
		}
		if ev.Progress.BytesPerSecond != nil {
			t.Fatalf("expected negative bytes_per_second to be dropped, got %v", *ev.Progress.BytesPerSecond)
		}
		if ev.Progress.BytesDone == nil || *ev.Progress.BytesDone != 512 {
			t.Fatalf("expected bytes_done=512 preserved, got %v", ev.Progress.BytesDone)
		}
	})
}

func TestJobProgressBytesPerSecondRejectsInvalidFloats(t *testing.T) {
	invalidRates := []float64{math.NaN(), math.Inf(1), math.Inf(-1), -0.001, -42.0}
	for _, rate := range invalidRates {
		r := rate
		bytesDone := int64(2048)
		p := &JobProgress{
			Stage:          "download",
			BytesDone:      &bytesDone,
			BytesPerSecond: &r,
		}
		cloned := p.Clone()
		if cloned.BytesPerSecond != nil {
			t.Fatalf("Clone() did not drop invalid bytes_per_second %v", rate)
		}
		if _, err := json.Marshal(cloned); err != nil {
			t.Fatalf("Marshal(cloned) failed for %v: %v", rate, err)
		}
		ev := ProgressEvent(1, "2026-12-15T00:00:00Z", p)
		if ev.BytesPerSecond != nil {
			t.Fatalf("ProgressEvent() did not drop invalid bytes_per_second %v", rate)
		}
		redacted := redactRemoteProgress(p)
		if redacted == nil || redacted.BytesPerSecond != nil {
			t.Fatalf("redactRemoteProgress() did not drop invalid bytes_per_second %v", rate)
		}
		redactedEv := redactRemoteJobEvent(JobEvent{
			Seq:            1,
			Type:           "progress",
			Stage:          "download",
			BytesPerSecond: &r,
		})
		if redactedEv.BytesPerSecond != nil {
			t.Fatalf("redactRemoteJobEvent() did not drop invalid bytes_per_second %v", rate)
		}
	}
}

func TestEventHubPreservesBytesPerSecondOnJobAndGlobalEvents(t *testing.T) {
	hub := NewEventHub(EventHubOptions{})
	jobSub := hub.SubscribeJob("dl-1", 0, nil)
	defer jobSub.Unsubscribe()
	globalSub := hub.SubscribeGlobal(nil)
	defer globalSub.Unsubscribe()

	rate := 18_500_000.0
	done := int64(10_000_000)
	total := int64(50_000_000)
	published := hub.Publish(
		"dl-1",
		"ref/download",
		ProgressEvent(0, "2026-12-15T00:00:00Z", &JobProgress{
			Stage:          "download",
			BytesDone:      &done,
			BytesTotal:     &total,
			BytesPerSecond: &rate,
		}),
		nil,
	)
	if published.BytesPerSecond == nil || *published.BytesPerSecond != rate {
		t.Fatalf("expected published bytes_per_second=%v, got %v", rate, published.BytesPerSecond)
	}
	gotJob := <-jobSub.Events()
	if gotJob.BytesPerSecond == nil || *gotJob.BytesPerSecond != rate {
		t.Fatalf("expected job event bytes_per_second=%v, got %v", rate, gotJob.BytesPerSecond)
	}
	gotGlobal := <-globalSub.Events()
	if gotGlobal.Progress == nil || gotGlobal.Progress.BytesPerSecond == nil || *gotGlobal.Progress.BytesPerSecond != rate {
		t.Fatalf("expected global event bytes_per_second=%v, got %+v", rate, gotGlobal.Progress)
	}
}
