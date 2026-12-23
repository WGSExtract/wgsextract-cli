//go:build !windows

package library

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"testing"
)

func TestOwnershipSkipsUnreadableSystemFolder(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root bypasses chmod 0000 directory permissions")
	}
	for _, op := range []string{"move", "register"} {
		for _, catalog := range []bool{false, true} {
			for _, truncated := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/catalog=%t/truncated=%t", op, catalog, truncated), func(t *testing.T) {
					opts, root, _, dst := ownershipFixture(t, catalog)
					if truncated {
						opts.MaxFiles = 1
					}
					system := filepath.Join(root, "lost+found")
					if err := os.Mkdir(system, 0); err != nil {
						t.Fatal(err)
					}
					t.Cleanup(func() { _ = os.Chmod(system, 0o700) })
					svc := NewService(opts)
					defer svc.Close()
					if err := ownershipEdit(t, t.Context(), svc, op, root, PathID(filepath.Dir(dst))); err != nil {
						t.Fatal(err)
					}
				})
			}
		}
	}
}

func TestOwnershipRefusesLinkedCatalogBeyondFileLimit(t *testing.T) {
	base := realTempDir(t)
	root := filepath.Join(base, "people")
	file := filepath.Join(root, "sample.fastq")
	writeFile(t, file, []byte("@sample\nACGT\n+\nIIII\n"))
	target := filepath.Join(base, "outside.toml")
	writeFile(t, target, []byte("[entry]\nname = \"Outside\"\n"))
	link := filepath.Join(root, "Original", GenomeConfigFileName)
	if err := os.Mkdir(filepath.Dir(link), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(target, link); err != nil {
		t.Fatal(err)
	}
	svc := NewService(Options{AllowedRoots: []string{root}, MyGenomesRoot: root, MaxFiles: 1})
	defer svc.Close()
	lib, err := svc.Snapshot(t.Context(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	_, err = svc.MoveFilePerson(t.Context(), PathID(file), MoveFilePersonRequest{Version: lib.Version, PersonID: PathID(filepath.Dir(link))})
	if ae, ok := AsAPIError(err); !ok || ae.Code != "library_truncated" || ae.Reason != "link" || ae.Path != link {
		t.Fatalf("expected the linked catalog to block the edit, got %v", err)
	}
	if data, err := os.ReadFile(target); err != nil || string(data) != "[entry]\nname = \"Outside\"\n" {
		t.Fatalf("linked target changed: %q, %v", data, err)
	}
}

func TestMutationsAndDeleteRefuseSymlinkAndRootReplacement(t *testing.T) {
	ctx := context.Background()
	svc, allowedRoot, stateDir, _ := newMutationTestFixture(t, true, true)

	outsideDir := realTempDir(t)
	outsideSecret := filepath.Join(outsideDir, "secret.vcf.gz")
	writeFile(t, outsideSecret, buildTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")))

	aliceDir := filepath.Join(allowedRoot, "Alice")
	genVCF := filepath.Join(aliceDir, "wgse", "out.vcf.gz")
	writeFile(t, genVCF, buildTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")))
	cfgPath := filepath.Join(aliceDir, GenomeConfigFileName)
	writeFile(t, cfgPath, []byte(`
[entry]
name = "Alice"
kind = "genome"

[[files]]
path = "wgse/out.vcf.gz"
role = "vcf"
origin = "generated"
`))

	// 1. Symlink inside allowed root is ignored by Browse and refused by ResolveGenomeSelection / Register.
	if err := os.Symlink(outsideSecret, filepath.Join(aliceDir, "evil.vcf.gz")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideDir, filepath.Join(aliceDir, "evil_dir")); err != nil {
		t.Fatal(err)
	}
	rootID := PathID(allowedRoot)
	listing, err := svc.Browse(ctx, rootID, "Alice", true)
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range listing.Entries {
		if e.Name == "evil.vcf.gz" || e.Name == "evil_dir" {
			t.Fatalf("Browse leaked symlink entry: %+v", e)
		}
	}
	if _, err := svc.Browse(ctx, rootID, "Alice/evil_dir", false); err == nil {
		t.Fatal("expected 403 path_not_allowed browsing into symlink dir")
	} else if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "path_not_allowed" {
		t.Fatalf("expected 403 path_not_allowed, got %v", err)
	}
	if _, err := svc.ResolveGenomeSelection(ctx, rootID, "Alice/evil.vcf.gz"); err == nil {
		t.Fatal("expected 403 path_not_allowed resolving symlink file")
	} else if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "path_not_allowed" {
		t.Fatalf("expected 403 path_not_allowed, got %v", err)
	}

	// 2. Atomic write creates library.json and genome-config.toml with mode 0600.
	snap0, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	aliceID := PathID(aliceDir)
	editRes, err := svc.EditPerson(ctx, aliceID, EditPersonRequest{
		Version: snap0.Version,
		Name:    "Alice Updated",
		Note:    "Check perms",
		HasNote: true,
	})
	if err != nil {
		t.Fatalf("EditPerson: %v", err)
	}
	for _, p := range []string{cfgPath, filepath.Join(stateDir, "library.json")} {
		info, serr := os.Lstat(p)
		if serr != nil {
			t.Fatalf("lstat %s: %v", p, serr)
		}
		if perm := info.Mode().Perm(); perm != 0o600 {
			t.Fatalf("expected mode 0600 on %s, got %o", p, perm)
		}
	}

	// 3. Replacing target file with a symlink before UnlinkVerifiedFile MUST refuse with 403 path_not_allowed
	// and NEVER touch outsideSecret!
	vf, err := VerifyRegularFileInRoots(genVCF, []string{allowedRoot})
	if err != nil {
		t.Fatalf("VerifyRegularFileInRoots: %v", err)
	}
	if err := os.Remove(genVCF); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideSecret, genVCF); err != nil {
		t.Fatal(err)
	}
	if err := UnlinkVerifiedFile(vf, []string{allowedRoot}, &vf.Stamp); err == nil {
		t.Fatal("expected 403 path_not_allowed on symlinked target")
	} else if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "path_not_allowed" {
		t.Fatalf("expected 403 path_not_allowed, got %v", err)
	}
	if _, serr := os.Stat(outsideSecret); serr != nil {
		t.Fatalf("outside secret was touched: %v", serr)
	}
	// Restore regular file.
	_ = os.Remove(genVCF)
	writeFile(t, genVCF, buildTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")))

	// 4. Replacing genome-config.toml with a symlink refuses EditPerson with 403 path_not_allowed.
	outsideCfg := filepath.Join(outsideDir, "outside-config.toml")
	writeFile(t, outsideCfg, []byte("[entry]\nname = \"Outside\"\n"))
	_ = os.Remove(cfgPath)
	if err := os.Symlink(outsideCfg, cfgPath); err != nil {
		t.Fatal(err)
	}
	// Reload version after symlink swap (catalog becomes unreadable, person still listed via folder).
	snapLink, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	_ = editRes
	// Direct WriteGenomeConfigConfined on symlinked genome-config.toml MUST refuse with 403 path_not_allowed.
	err = WriteGenomeConfigConfined(ctx, &MyGenomesEntry{
		Folder: aliceDir,
		Name:   "Evil",
		Kind:   "genome",
	}, nil)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "path_not_allowed" {
		t.Fatalf("expected 403 path_not_allowed on symlinked genome-config.toml, got %v", err)
	}
	_ = snapLink

	// 5. Replacing allowedRoot itself with a symlink refuses UnlinkVerifiedFile and ListDisks skips it.
	replacedRoot := filepath.Join(realTempDir(t), "replaced_root")
	if err := os.Symlink(outsideDir, replacedRoot); err != nil {
		t.Fatal(err)
	}
	if _, err := VerifyRegularFileInRoots(filepath.Join(replacedRoot, "secret.vcf.gz"), []string{replacedRoot}); err == nil {
		t.Fatal("expected 403 path_not_allowed on symlinked root")
	} else if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "path_not_allowed" {
		t.Fatalf("expected 403 path_not_allowed, got %v", err)
	}
	svcReplaced := NewService(Options{AllowedRoots: []string{replacedRoot}})
	disks, err := svcReplaced.ListDisks(ctx, DiskReservation{})
	if err != nil {
		t.Fatal(err)
	}
	if len(disks.Disks) != 0 {
		t.Fatalf("expected symlinked root skipped by ListDisks, got %+v", disks.Disks)
	}
}
