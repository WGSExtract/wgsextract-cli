package server

import (
	"context"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestDeepScanRejectsFailedExitAfterDone(t *testing.T) {
	py, _ := isolatedPythonExecutable(t)
	root := setupMockScanModules(t, "", `import json, sys
_ = sys.stdin.readline()
print(json.dumps({"event":"done", "plan":{"schema":"wgsextract.mygenomes-plan/1", "scanned":[], "layout":"auto", "origin_mode":"auto", "depth":"deep", "entries":[], "singlets":[]}}), flush=True)
sys.exit(7)
`)
	t.Setenv("PYTHONPATH", root)
	_, _, cancelled, err := runDeepScanSubprocess(context.Background(), py, jobs.LibraryScanRequest{Path: "exit-check"}, make(chan struct{}), nil)
	if cancelled || err == nil {
		t.Fatalf("cancelled=%v error=%v; want failed scan", cancelled, err)
	}
}
