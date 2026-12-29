package library

import (
	"context"
	"path/filepath"
	"testing"
)

func TestCommitRegistryRescanDetachedAfterOwnershipTransfer(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	root := realTempDir(t)
	writeFile(t, filepath.Join(root, "sample.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))
	called := false
	svc := NewService(Options{AllowedRoots: []string{root}, Workers: 1, IsOnlineOnlyPath: func(scanCtx context.Context, path string) (bool, error) {
		called = true
		cancel()
		return false, scanCtx.Err()
	}})
	defer svc.Close()
	inv := &mutationInventory{ownershipTransferred: true}
	if _, err := svc.commitRegistryAndRescanLocked(ctx, inv, false); err != nil {
		t.Fatalf("committed transfer lost receipt: %v", err)
	}
	if !called {
		t.Fatal("rescan cancellation hook not reached")
	}
}
