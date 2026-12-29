//go:build windows

package jobs

import (
	"os"
	"path/filepath"
	"strconv"
	"testing"
)

func TestPIDExistsRejectsWrappedPID(t *testing.T) {
	if strconv.IntSize < 64 {
		t.Skip("requires 64-bit int")
	}
	pid := int(int64(os.Getpid()) + (1 << 32))
	if pidExists(pid) {
		t.Fatalf("out-of-range PID %d wrapped to live process", pid)
	}
	if !pidExists(os.Getpid()) {
		t.Fatal("current process is not live")
	}
}

func TestWorkspaceLeaseIgnoresOutOfRangeMarker(t *testing.T) {
	if strconv.IntSize < 64 {
		t.Skip("requires 64-bit int")
	}
	root := t.TempDir()
	activity := filepath.Join(root, "workspace-activity")
	if err := os.Mkdir(activity, 0700); err != nil {
		t.Fatal(err)
	}
	marker := filepath.Join(activity, "move-"+strconv.FormatInt(int64(os.Getpid())+(1<<32), 10)+"-abcdef")
	if err := os.WriteFile(marker, nil, 0600); err != nil {
		t.Fatal(err)
	}
	lease, err := HoldWorkspaceInDir(root)
	if err != nil {
		t.Fatal(err)
	}
	defer lease.Release()
	if _, err := os.Stat(marker); err != nil {
		t.Fatalf("invalid marker was deleted: %v", err)
	}
}
