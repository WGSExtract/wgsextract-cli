package dataless

import (
	"runtime"
	"testing"
)

func TestWithoutMaterializationAndProbe(t *testing.T) {
	called := false
	if err := WithoutMaterialization(func() error {
		called = true
		return nil
	}); err != nil {
		t.Fatalf("WithoutMaterialization: %v", err)
	}
	if !called {
		t.Fatal("callback was not executed")
	}

	res, err := Probe()
	if err != nil {
		t.Fatalf("Probe: %v (res=%+v)", err, res)
	}
	if runtime.GOOS == "darwin" {
		if !res.Supported || res.SetOffReturnCode != 0 || res.RestoreReturnCode != 0 || !res.ThreadIsolationVerified {
			t.Fatalf("unexpected Darwin probe result: %+v", res)
		}
		if res.PolicyInsideScope != IOPolMaterializeDatalessFilesOff {
			t.Fatalf("expected OFF policy inside scope, got %+v", res)
		}
		if res.PolicyAfterRestore != res.InitialPolicy {
			t.Fatalf("expected restored policy %d, got %d", res.InitialPolicy, res.PolicyAfterRestore)
		}
	} else if res.Supported {
		t.Fatalf("expected Supported=false on %s", runtime.GOOS)
	}
}
