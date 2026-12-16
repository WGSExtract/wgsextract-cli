package server

import (
	"testing"
	"time"
)

func TestFileTimeAfterReceiptEdgeCases(t *testing.T) {
	t.Parallel()

	baseSec := time.Date(2026, 12, 16, 4, 5, 54, 0, time.UTC)

	// 1. Zero timestamp must fail closed.
	if !fileTimeAfterReceipt(baseSec.UnixNano(), parsedJobTimestamp{}) {
		t.Fatal("expected zero parsedJobTimestamp to fail closed (return true)")
	}

	// 2. Whole-second RFC3339 ("Z" and "+00:00") accepts same second, rejects next second.
	for _, raw := range []string{"2026-12-16T04:05:54Z", "2026-12-16T04:05:54+00:00"} {
		ts, err := parseJobTimestamp(raw, 0)
		if err != nil {
			t.Fatalf("parseJobTimestamp(%q): %v", raw, err)
		}
		if ts.hasFraction {
			t.Fatalf("parseJobTimestamp(%q).hasFraction = true, want false", raw)
		}
		if fileTimeAfterReceipt(baseSec.Add(350*time.Millisecond).UnixNano(), ts) {
			t.Fatalf("expected %s to accept +350ms", raw)
		}
		if fileTimeAfterReceipt(baseSec.Add(999_999_999*time.Nanosecond).UnixNano(), ts) {
			t.Fatalf("expected %s to accept +999_999_999ns", raw)
		}
		if !fileTimeAfterReceipt(baseSec.Add(time.Second).UnixNano(), ts) {
			t.Fatalf("expected %s to reject +1s", raw)
		}
	}

	// 3. Explicit zero-fraction RFC3339 (".000000000Z") must use exact comparison.
	tsZeroFrac, err := parseJobTimestamp("2026-12-16T04:05:54.000000000Z", 0)
	if err != nil {
		t.Fatalf("parseJobTimestamp(.000000000Z): %v", err)
	}
	if !tsZeroFrac.hasFraction {
		t.Fatal("expected .000000000Z to set hasFraction=true")
	}
	if fileTimeAfterReceipt(baseSec.UnixNano(), tsZeroFrac) {
		t.Fatal("expected .000000000Z to accept exact +0ns")
	}
	if !fileTimeAfterReceipt(baseSec.Add(1*time.Nanosecond).UnixNano(), tsZeroFrac) {
		t.Fatal("expected .000000000Z to reject +1ns")
	}
	if !fileTimeAfterReceipt(baseSec.Add(350*time.Millisecond).UnixNano(), tsZeroFrac) {
		t.Fatal("expected .000000000Z to reject +350ms")
	}

	// 4. Exact internal nanosecond timestamp overrides whole-second wire string,
	//    even when exactNs lands on an exact whole second.
	tsExactWhole, err := parseJobTimestamp("2026-12-16T04:05:54+00:00", baseSec.UnixNano())
	if err != nil {
		t.Fatalf("parseJobTimestamp(exact whole): %v", err)
	}
	if !tsExactWhole.hasFraction {
		t.Fatal("expected exactNs > 0 to set hasFraction=true")
	}
	if !fileTimeAfterReceipt(baseSec.Add(1*time.Nanosecond).UnixNano(), tsExactWhole) {
		t.Fatal("expected exactNs whole-second boundary to reject +1ns")
	}

	// 5. Overflow-free comparison near and beyond int64 UnixNano max (2262-04-11T23:47:16.854775807Z).
	nearMaxSec := time.Date(2262, 4, 11, 23, 47, 16, 0, time.UTC)
	tsNearMax, err := parseJobTimestamp("2262-04-11T23:47:16Z", 0)
	if err != nil {
		t.Fatalf("parseJobTimestamp(near max): %v", err)
	}
	if fileTimeAfterReceipt(nearMaxSec.Add(500*time.Millisecond).UnixNano(), tsNearMax) {
		t.Fatal("expected 2262-04-11T23:47:16Z to accept +500ms without int64 overflow")
	}
	tsBeyondMax, err := parseJobTimestamp("2262-04-11T23:47:17Z", 0)
	if err != nil {
		t.Fatalf("parseJobTimestamp(beyond max): %v", err)
	}
	if fileTimeAfterReceipt(nearMaxSec.Add(500*time.Millisecond).UnixNano(), tsBeyondMax) {
		t.Fatal("expected 2262-04-11T23:47:17Z to accept earlier timestamp without int64 overflow")
	}
}
