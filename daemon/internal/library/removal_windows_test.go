package library

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestRemovalMixedOfflineIndex(t *testing.T) {
	svc, root, _, _ := newMutationTestFixture(t, true, true)
	defer svc.Close()
	folder := filepath.Join(root, "Alice")
	path := filepath.Join(folder, "wgse", "made.bam")
	idx := path + ".bai"
	writeFile(t, path, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, idx, []byte("BAI\x01"))
	name, err := syscall.UTF16PtrFromString(idx)
	if err != nil {
		t.Fatal(err)
	}
	const offline = 0x1000
	if err := syscall.SetFileAttributes(name, offline); err != nil {
		t.Fatal(err)
	}
	if attrs, err := syscall.GetFileAttributes(name); err != nil || attrs&offline == 0 {
		t.Fatalf("offline flag missing: %#x %v", attrs, err)
	}
	pid := PathID(folder)
	preview, err := svc.PreviewRemovableOutputs(t.Context(), pid)
	if err != nil || len(preview.Files) != 1 || len(preview.Files[0].Indexes) != 1 {
		t.Fatalf("preview: %+v, %v", preview, err)
	}
	result, err := svc.DeleteOutputs(t.Context(), DeleteOutputsRequest{PersonID: pid, Version: preview.Version, Confirmed: true, FileIDs: []string{PathID(path)}})
	if err != nil || len(result.Deleted) != 2 {
		t.Fatalf("mixed removal: %+v, %v", result, err)
	}
}

func TestRemovalRootCase(t *testing.T) {
	base := realTempDir(t)
	root := filepath.Join(base, "data")
	mg := filepath.Join(root, "genomes")
	person := filepath.Join(mg, "Alice")
	file := filepath.Join(person, "wgse", "made.vcf")
	writeFile(t, strings.Replace(file, "genomes", "Genomes", 1), []byte(removalVCF))
	writeFile(t, filepath.Join(person, GenomeConfigFileName), []byte("[entry]\nname='Alice'\n[[files]]\npath='wgse/made.vcf'\norigin='generated'\nrole='vcf'\n"))
	svc := NewService(Options{AllowedRoots: []string{root}, AllowedRootsAccessOnly: true, MyGenomesRoot: mg, RegistryPath: filepath.Join(base, "state", "library.json"), AllowDestructive: true})
	defer svc.Close()
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	inv, err := svc.scanForMutationLocked(ctx)
	if err != nil {
		t.Fatal(err)
	}
	id := PathID(file)
	inv.locations[id] = strings.Replace(file, "genomes", "Genomes", 1)
	_, release, err := svc.lockRemoval(ctx, inv, []string{id}, "", false)
	if err != nil {
		t.Fatal(err)
	}
	release()
	if _, err := os.Stat(file); err != nil {
		t.Fatal(err)
	}
}
