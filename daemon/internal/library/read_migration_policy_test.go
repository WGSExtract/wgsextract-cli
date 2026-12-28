package library

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func TestReadMigrationDiscoveryWithoutMaterialization(t *testing.T) {
	for _, mode := range []string{"success", "policy-failure", "refused-catalogue", "missing-root"} {
		t.Run(mode, func(t *testing.T) {
			root := realTempDir(t)
			genomes := filepath.Join(root, "genomes")
			folder := filepath.Join(genomes, "Imported")
			config := filepath.Join(folder, GenomeConfigFileName)
			legacy := newHexToken16()
			if mode != "missing-root" {
				writeFile(t, config, []byte("[entry]\nname = 'Imported'\nkind = 'genome'\nlegacy_person_id = '"+legacy+"'\n"))
			}
			source := filepath.Join(root, "reads", "sample_R1.fq")
			writeFile(t, source, []byte("@r\nA\n+\nI\n"))
			fid := PathID(source)
			reg := &RegistryFile{Revision: newHexToken16(), Visibility: map[string]RegistryVisEntry{fid: {Hidden: true, Primary: &RemovedPrimaryRecord{PersonID: legacy, Slots: []string{"fastq_r1"}}}}}
			if mode == "refused-catalogue" {
				// Discovery must not turn a refused legacy marker into a new Imported-2 folder.
				reg.People = map[string]RegistryPerson{legacy: {Name: "Imported", Created: true}}
				reg.Assignments = map[string]RegistryAssignment{fid: {Person: legacy, Name: "Imported", Location: source}}
			}
			registry := filepath.Join(root, "state", "library.json")
			before, err := json.Marshal(reg)
			if err != nil {
				t.Fatal(err)
			}
			writeFile(t, registry, before)
			depth, scopes, probes := 0, 0, 0
			failing := true
			defer dataless.SetThreadPolicyHookForTest(func(policy int32, fn func() error) error {
				if policy != dataless.IOPolMaterializeDatalessFilesOff {
					t.Errorf("unexpected policy: %d", policy)
				}
				if depth == 0 {
					scopes++
					// Allow the registry read; refuse the next top-level scope (discovery).
					if mode == "policy-failure" && failing && scopes == 2 {
						return errors.New("policy refused")
					}
				}
				depth++
				defer func() { depth-- }()
				return fn()
			})()
			probe := func(_ context.Context, path string) (bool, error) {
				if PathKey(path) == PathKey(config) {
					probes++
					if depth == 0 && (mode != "refused-catalogue" || failing) {
						t.Error("genome config probed outside no-materialization scope")
					}
					if mode == "refused-catalogue" && failing {
						return true, errors.New("catalogue read refused")
					}
				}
				return false, nil
			}
			migrateLegacyRegistryToMyGenomes(t.Context(), genomes, registry, probe)
			after, err := os.ReadFile(registry)
			if err != nil {
				t.Fatal(err)
			}
			if mode == "success" {
				if probes == 0 {
					t.Error("fixture did not probe the genome config")
				}
				var got RegistryFile
				if err := json.Unmarshal(after, &got); err != nil {
					t.Fatal(err)
				}
				if got.Visibility[fid].Primary.PersonID != PathID(folder) {
					t.Fatal("held legacy ID not rekeyed")
				}
			} else {
				if !bytes.Equal(before, after) {
					t.Error("refused or missing discovery changed registry")
				}
				if mode == "policy-failure" && probes != 0 {
					t.Errorf("policy failure allowed %d catalogue probes", probes)
				}
				if mode == "missing-root" {
					if _, err := os.Stat(genomes); !os.IsNotExist(err) {
						t.Errorf("visibility-only migration created missing root: %v", err)
					}
				} else {
					children, err := os.ReadDir(genomes)
					if err != nil {
						t.Fatal(err)
					}
					if len(children) != 1 || children[0].Name() != "Imported" {
						t.Errorf("refused discovery created duplicate folder: %v", children)
					}
					// The unchanged records must be repairable on the next start.
					failing = false
					migrateLegacyRegistryToMyGenomes(t.Context(), genomes, registry, probe)
					got := ReadRegistryFile(t.Context(), registry, nil)
					if got.File == nil || got.File.Visibility[fid].Primary.PersonID != PathID(folder) {
						t.Fatal("retry did not rekey held legacy ID")
					}
				}
			}
		})
	}
}

func TestReadMigrationPlainVisibilitySkipsDiscovery(t *testing.T) {
	for _, existing := range []bool{false, true} {
		for _, emptyPrimary := range []bool{false, true} {
			name := "missing"
			if existing {
				name = "existing"
			}
			if emptyPrimary {
				name += "-empty-person"
			}
			t.Run(name, func(t *testing.T) {
				root := realTempDir(t)
				genomes := filepath.Join(root, "genomes")
				if existing {
					writeFile(t, filepath.Join(genomes, "Imported", GenomeConfigFileName), []byte("[entry]\nname='Imported'\nkind='genome'\n"))
				}
				vis := RegistryVisEntry{Hidden: true}
				if emptyPrimary {
					vis.Primary = &RemovedPrimaryRecord{Slots: []string{"fastq_r1"}}
				}
				reg := RegistryFile{Revision: newHexToken16(), Visibility: map[string]RegistryVisEntry{newHexToken16(): vis}}
				registry := filepath.Join(root, "state", "library.json")
				before, err := json.Marshal(reg)
				if err != nil {
					t.Fatal(err)
				}
				writeFile(t, registry, before)
				depth, scopes, probes := 0, 0, 0
				defer dataless.SetThreadPolicyHookForTest(func(policy int32, fn func() error) error {
					if policy != dataless.IOPolMaterializeDatalessFilesOff {
						t.Errorf("unexpected policy: %d", policy)
					}
					if depth == 0 {
						scopes++
					}
					depth++
					defer func() { depth-- }()
					return fn()
				})()
				migrateLegacyRegistryToMyGenomes(t.Context(), genomes, registry, func(_ context.Context, path string) (bool, error) {
					if filepath.Base(path) == GenomeConfigFileName {
						probes++
					}
					return false, nil
				})
				if scopes != 1 || probes != 0 {
					t.Errorf("plain visibility triggered discovery: scopes=%d catalogue probes=%d", scopes, probes)
				}
				if !existing {
					if _, err := os.Stat(genomes); !os.IsNotExist(err) {
						t.Errorf("plain visibility created missing root: %v", err)
					}
				}
				after, err := os.ReadFile(registry)
				if err != nil {
					t.Fatal(err)
				}
				if !bytes.Equal(before, after) {
					t.Error("plain visibility changed registry")
				}
			})
		}
	}
}
