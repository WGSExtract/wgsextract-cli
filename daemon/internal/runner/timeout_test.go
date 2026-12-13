package runner

import (
	"testing"
	"time"
)

func TestDefaultDataSourceTimeoutForOS(t *testing.T) {
	if got := DefaultDataSourceTimeoutForOS("windows"); got != 60*time.Second {
		t.Fatalf("windows timeout = %v, want 60s", got)
	}
	for _, goos := range []string{"linux", "darwin"} {
		if got := DefaultDataSourceTimeoutForOS(goos); got != 15*time.Second {
			t.Fatalf("%s timeout = %v, want 15s", goos, got)
		}
	}
}
