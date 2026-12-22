package server_test

import (
	"context"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func testManagerOptions(t *testing.T, opts jobs.ManagerOptions) jobs.ManagerOptions {
	t.Helper()
	if opts.ServerActivityDir == "" {
		opts.ServerActivityDir = t.TempDir()
	}
	if opts.DesktopDataDir == "" {
		opts.DesktopDataDir = filepath.Join(t.TempDir(), "desktop")
	}
	return opts
}

func newTestMCPManager(t *testing.T, allowJobs bool) *jobs.Manager {
	t.Helper()
	opts := testManagerOptions(t, jobs.ManagerOptions{StateDir: t.TempDir(), Allowed: []string{}})
	if !allowJobs {
		card := false
		opts.Card = &card
	}
	mgr, err := jobs.NewManager(opts)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := mgr.Close(context.Background()); err != nil {
			t.Error(err)
		}
	})
	return mgr
}
