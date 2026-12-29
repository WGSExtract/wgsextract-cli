package library

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestOutputDeletionReconcilesCompletedPaths(t *testing.T) {
	for _, operation := range []string{"DeleteOutputs", "RemovePerson"} {
		for _, fault := range []string{"secondUnlink", "catalogConflict"} {
			t.Run(operation+"/"+fault, func(t *testing.T) {
				ctx := context.Background()
				svc, root, state, _ := newMutationTestFixture(t, true, true)
				folder := filepath.Join(root, "Alice")
				pid := PathID(folder)
				catalog := filepath.Join(folder, GenomeConfigFileName)
				text := "[entry]\nname = \"Alice\"\nkind = \"genome\"\n"
				var paths, ids []string
				reg := RegistryFile{Revision: "initial", Origins: map[string]Origin{}}
				for _, name := range []string{"a.vcf", "b.vcf"} {
					path := filepath.Join(folder, "wgse", name)
					writeFile(t, path, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))
					text += "\n[[files]]\npath = \"wgse/" + name + "\"\nrole = \"vcf\"\norigin = \"generated\"\n"
					paths = append(paths, path)
					ids = append(ids, PathID(path))
					reg.Origins[PathID(path)] = OriginGenerated
				}
				writeFile(t, catalog, []byte(text))
				registry := filepath.Join(state, "library.json")
				data, err := json.Marshal(reg)
				if err != nil {
					t.Fatal(err)
				}
				writeFile(t, registry, data)
				preview, err := svc.PreviewRemovableOutputs(ctx, pid)
				if err != nil || len(preview.Files) != 2 {
					t.Fatalf("preview=%+v err=%v", preview, err)
				}
				var unlinkGen uint64
				svc.unlinkOutput = func(target VerifiedFile, roots []string, stamp *FileStamp) error {
					unlinkGen = svc.cache.currentGen()
					if target.Path == paths[1] {
						if fault == "secondUnlink" {
							return os.ErrPermission
						}
						writeFile(t, catalog, []byte(text+"\n# concurrent edit\n"))
					}
					return UnlinkVerifiedFile(target, roots, stamp)
				}
				var deleted []string
				var refreshRequired bool
				if operation == "DeleteOutputs" {
					var res *DeleteOutputsResult
					res, err = svc.DeleteOutputs(ctx, DeleteOutputsRequest{Version: preview.Version, Confirmed: true, PersonID: pid, FileIDs: ids})
					if res != nil {
						deleted = res.Deleted
						refreshRequired = res.RefreshRequired
					}
				} else {
					var res *LibraryPersonRemoved
					res, err = svc.RemovePerson(ctx, pid, RemovePersonRequest{Version: preview.Version, Confirmed: true, DeleteOutputs: true, DeleteFileIDs: ids})
					if res != nil {
						deleted = res.Deleted
					}
				}
				want := paths
				if fault == "secondUnlink" {
					want = paths[:1]
					if !errors.Is(err, os.ErrPermission) {
						t.Fatalf("missing unlink error: %v", err)
					}
				} else if operation == "DeleteOutputs" {
					if err != nil || !refreshRequired {
						t.Errorf("completed deletion must request refresh: refresh=%v err=%v", refreshRequired, err)
					}
				} else if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" {
					t.Errorf("missing catalog conflict: %v", err)
				}
				if !slices.Equal(deleted, want) {
					t.Errorf("reported deleted paths: %v, want %v", deleted, want)
				}
				if svc.cache.currentGen() <= unlinkGen {
					t.Error("cache not invalidated after unlink")
				}
				data, err = os.ReadFile(registry)
				if err != nil {
					t.Fatal(err)
				}
				var after RegistryFile
				if err := json.Unmarshal(data, &after); err != nil {
					t.Fatal(err)
				}
				for i, path := range paths {
					_, statErr := os.Stat(path)
					_, registered := after.Origins[ids[i]]
					if os.IsNotExist(statErr) != (i < len(want)) || registered != (i >= len(want)) {
						t.Errorf("%s stat=%v, registered=%v", path, statErr, registered)
					}
				}
				data, err = os.ReadFile(catalog)
				if err != nil {
					t.Fatal(err)
				}
				if fault == "secondUnlink" {
					if strings.Contains(string(data), "a.vcf") || !strings.Contains(string(data), "b.vcf") || strings.Contains(string(data), "removed = true") {
						t.Errorf("catalog after partial unlink: %s", data)
					}
				} else if string(data) != text+"\n# concurrent edit\n" {
					t.Error("concurrent catalog edit overwritten")
				}
			})
		}
	}
}
