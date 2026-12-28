package library

import (
	"context"
	"errors"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"testing"
)

func TestBrowseThreadPolicyFailure(t *testing.T) {
	root := realTempDir(t)
	svc := NewService(Options{AllowedRoots: []string{root}})
	defer svc.Close()
	failure := errors.New("injected thread policy setup failure")
	defer dataless.SetThreadPolicyHookForTest(func(int32, func() error) error { return failure })()
	if got, err := svc.Browse(context.Background(), PathID(root), "", false); !errors.Is(err, failure) {
		t.Fatalf("Browse = %+v, %v; want setup error", got, err)
	}
}
