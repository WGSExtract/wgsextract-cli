package library

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"
)

type deletionFixture struct {
	svc                               *Service
	personID, made, registry, catalog string
	// duringScan runs once, after a request has read library.json and before it deletes.
	duringScan func()
}

func newDeletionFixture(t *testing.T) *deletionFixture {
	t.Helper()
	base := realTempDir(t)
	root, state := filepath.Join(base, "genomes"), filepath.Join(base, "state")
	person := filepath.Join(root, "Alice")
	for _, dir := range []string{filepath.Join(person, "wgse"), state} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	f := &deletionFixture{
		personID: PathID(person), made: filepath.Join(person, "wgse", "made.vcf.gz"),
		registry: filepath.Join(state, "library.json"), catalog: filepath.Join(person, GenomeConfigFileName),
	}
	writeFile(t, f.made, buildTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")))
	writeFile(t, f.catalog, []byte("[entry]\nname = \"Alice\"\nkind = \"genome\"\n\n[[files]]\npath = \"wgse/made.vcf.gz\"\nrole = \"vcf\"\norigin = \"generated\"\n"))
	writeFile(t, f.registry, []byte(`{"revision":"r1","assignments":{},"people":{},"visibility":{}}`))
	f.svc = NewService(Options{
		AllowedRoots: []string{root}, MyGenomesRoot: root, RegistryPath: f.registry, AllowDestructive: true,
		IsOnlineOnlyPath: func(_ context.Context, path string) (bool, error) {
			if run := f.duringScan; run != nil && path == f.made {
				f.duringScan = nil
				run()
			}
			return false, nil
		},
	})
	return f
}

// Deleted files can't be restored, so a record that can't be updated must stop the
// deletion before it starts, not fail after it (#2995).
func TestDeletionStopsBeforeUnlinkingWhenItCannotBeRecorded(t *testing.T) {
	ctx := context.Background()
	for name, remove := range map[string]func(*deletionFixture, string) error{
		"delete outputs": func(f *deletionFixture, version string) error {
			_, err := f.svc.DeleteOutputs(ctx, DeleteOutputsRequest{
				Version: version, Confirmed: true, PersonID: f.personID, FileIDs: []string{PathID(f.made)},
			})
			return err
		},
		"remove person": func(f *deletionFixture, version string) error {
			_, err := f.svc.RemovePerson(ctx, f.personID, RemovePersonRequest{
				Version: version, Confirmed: true, DeleteOutputs: true, DeleteFileIDs: []string{PathID(f.made)},
			})
			return err
		},
	} {
		for _, record := range []string{"library.json", GenomeConfigFileName, "none"} {
			f := newDeletionFixture(t)
			preview, err := f.svc.PreviewRemovableOutputs(ctx, f.personID)
			if err != nil || len(preview.Files) != 1 {
				t.Fatalf("preview = %+v, %v", preview, err)
			}
			changed := map[string]string{"library.json": f.registry, GenomeConfigFileName: f.catalog}[record]
			f.duringScan = func() {
				if changed == "" {
					return
				}
				later := time.Now().Add(time.Hour)
				if err := os.Chtimes(changed, later, later); err != nil {
					t.Error(err)
				}
			}
			err = remove(f, preview.Version)
			if f.duringScan != nil {
				t.Fatal("the scan didn't reach the output")
			}
			_, statErr := os.Stat(f.made)
			if changed == "" {
				if err != nil || !os.IsNotExist(statErr) {
					t.Errorf("%s: unchanged records: err = %v, file: %v", name, err, statErr)
				}
				continue
			}
			if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" {
				t.Errorf("%s with a changed %s: err = %v, want library_changed", name, record, err)
			}
			if statErr != nil {
				t.Errorf("%s with a changed %s: the output was deleted anyway", name, record)
			}
		}
	}
}

// Two unavailable IDs establish nothing, so such a record can't be written either.
func TestDeletionRecordsNeedACompleteFileID(t *testing.T) {
	ctx := context.Background()
	f := newDeletionFixture(t)
	for name, spoil := range map[string]func(*mutationInventory){
		"library.json": func(inv *mutationInventory) { *inv.regStamp = withFileID(*inv.regStamp, "") },
		GenomeConfigFileName: func(inv *mutationInventory) {
			s := inv.catalogByFolder[filepath.Dir(f.catalog)].ConfigStamp
			*s = withFileID(*s, "")
		},
		"none": func(*mutationInventory) {},
	} {
		inv, err := f.svc.scanForMutationLocked(ctx)
		if err != nil {
			t.Fatal(err)
		}
		spoil(inv)
		err = inv.checkDeletionCanBeRecorded(ctx, map[string][]string{f.personID: {f.made}}, nil)
		if ae, ok := AsAPIError(err); (name == "none") != (err == nil) || (err != nil && (!ok || ae.Code != "library_changed")) {
			t.Errorf("%s without a complete ID: err = %v", name, err)
		}
	}
}
