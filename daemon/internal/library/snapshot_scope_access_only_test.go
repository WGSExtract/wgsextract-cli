package library

import (
	"testing"
)

func TestSnapshotScopeAccessOnly(t *testing.T) {
	a := buildSnapshotScopeFingerprint(Options{}, nil, nil, nil, "", RegistryReadResult{}, nil)
	b := buildSnapshotScopeFingerprint(Options{AllowedRootsAccessOnly: true}, nil, nil, nil, "", RegistryReadResult{}, nil)
	if sameSnapshotScope(a, b) {
		t.Fatal("access-only mode reused discovery snapshot")
	}
}
