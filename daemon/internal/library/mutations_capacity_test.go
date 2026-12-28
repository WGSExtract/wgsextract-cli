package library

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestCatalogEditsAtRegistryCapacity(t *testing.T) {
	for _, operation := range []string{"remove", "visibility", "origin"} {
		t.Run(operation, func(t *testing.T) {
			ctx := context.Background()
			svc, root, state, _ := newMutationTestFixture(t, true, false)
			folder := filepath.Join(root, "Alice")
			file := filepath.Join(folder, "sample.vcf")
			writeFile(t, file, []byte("##fileformat=VCFv4.2\n"))
			writeFile(t, filepath.Join(folder, GenomeConfigFileName), []byte("[entry]\nname = \"Alice\"\nkind = \"genome\"\n"))
			reg := RegistryFile{Revision: "full", People: map[string]RegistryPerson{}, Visibility: map[string]RegistryVisEntry{}, Origins: map[string]Origin{}}
			for i := 0; i < MaxRegistryRecords; i++ {
				id := fmt.Sprintf("%032x", i)
				switch operation {
				case "remove":
					reg.People[id] = RegistryPerson{Removed: true}
				case "visibility":
					reg.Visibility[id] = RegistryVisEntry{Hidden: true}
				case "origin":
					reg.Origins[id] = OriginLab
				}
			}
			data, err := json.Marshal(reg)
			if err != nil {
				t.Fatal(err)
			}
			registry := filepath.Join(state, "library.json")
			writeFile(t, registry, data)
			snap, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
			if err != nil {
				t.Fatal(err)
			}
			switch operation {
			case "remove":
				_, err = svc.RemovePerson(ctx, PathID(folder), RemovePersonRequest{Version: snap.Version, Confirmed: true})
			case "visibility":
				_, err = svc.SetVisibility(ctx, PathID(file), snap.Version, true, false)
			case "origin":
				_, err = svc.SetFileOrigin(ctx, PathID(file), snap.Version, OriginGenerated)
			}
			if err != nil {
				t.Fatalf("catalog-only %s at capacity: %v", operation, err)
			}
			data, err = os.ReadFile(registry)
			if err != nil {
				t.Fatal(err)
			}
			var after RegistryFile
			if err := json.Unmarshal(data, &after); err != nil {
				t.Fatal(err)
			}
			if len(after.People) != len(reg.People) || len(after.Visibility) != len(reg.Visibility) || len(after.Origins) != len(reg.Origins) {
				t.Fatal("catalog-only edit changed registry counts")
			}
			// With the same full registry, a new registry key must still be refused.
			svc = NewService(Options{AllowedRoots: []string{root}, RegistryPath: registry})
			other := filepath.Join(root, "Bob", "other.vcf")
			writeFile(t, other, []byte("##fileformat=VCFv4.2\n"))
			snap, err = svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
			if err != nil {
				t.Fatal(err)
			}
			switch operation {
			case "remove":
				_, err = svc.RemovePerson(ctx, PathID(filepath.Dir(other)), RemovePersonRequest{Version: snap.Version, Confirmed: true})
			case "visibility":
				_, err = svc.SetVisibility(ctx, PathID(other), snap.Version, true, false)
			case "origin":
				_, err = svc.SetFileOrigin(ctx, PathID(other), snap.Version, OriginGenerated)
			}
			if err == nil || !strings.Contains(err.Error(), "edit limit") {
				t.Fatalf("registry insert at capacity: %v", err)
			}
		})
	}
}
