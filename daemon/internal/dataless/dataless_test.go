package dataless

import (
	"errors"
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

func TestIsWindowsCloudOfflineAttributes(t *testing.T) {
	cases := []struct {
		name  string
		attrs uint32
		want  bool
	}{
		{"normal_file", 0x20, false},
		{"offline_file", WindowsFileAttributeOffline, true},
		{"recall_on_open", WindowsFileAttributeRecallOnOpen, true},
		{"recall_on_data_access", WindowsFileAttributeRecallOnDataAccess, true},
		{"offline_directory_excluded", WindowsFileAttributeDirectory | WindowsFileAttributeOffline, false},
		{"recall_directory_excluded", WindowsFileAttributeDirectory | WindowsFileAttributeRecallOnDataAccess, false},
	}
	for _, tc := range cases {
		if got := IsWindowsCloudOfflineAttributes(tc.attrs); got != tc.want {
			t.Errorf("%s (0x%x): got %v, want %v", tc.name, tc.attrs, got, tc.want)
		}
	}
}

func TestThreadPolicyHookPropagatesFailureWithoutCallback(t *testing.T) {
	wantErr := errors.New("setiopolicy_np failed")
	restore := SetThreadPolicyHookForTest(func(_ int32, _ func() error) error {
		return wantErr
	})
	defer restore()

	called := false
	err := WithoutRecall(func() error {
		called = true
		return nil
	})
	if !errors.Is(err, wantErr) {
		t.Fatalf("WithoutRecall err = %v, want %v", err, wantErr)
	}
	if called {
		t.Fatal("callback must not run when thread policy setup fails")
	}
}
