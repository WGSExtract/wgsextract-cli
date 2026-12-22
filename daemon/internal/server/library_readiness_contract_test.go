package server

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func TestNativeLibraryReadinessGETMatchesClosedSchema(t *testing.T) {
	defs := loadServerResponsesSchemaDefs(t)
	vcf := "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t2\t.\tA\tG\t.\tPASS\t.\n"
	unsortedVCF := vcf + "1\t1\t.\tA\tT\t.\tPASS\t.\n"
	newCopy, existingCopy := true, false
	for _, tc := range []struct {
		name, filename, op string
		content            []byte
		newCopy            *bool
		fileScoped         bool
	}{
		{"compress_new_copy", "sample.vcf", "vcf/compress", []byte(vcf), &newCopy, false},
		{"compress_existing_copy", "sample.gvcf", "vcf/compress", []byte(vcf), &existingCopy, false},
		{"sort_new_copy", "sample.vcf", "vcf/sort", []byte(unsortedVCF), &newCopy, false},
		// A directory root allows a sorted copy. File-scoped access permits the
		// input but not its directory, so the scanner offers the non-copy mode.
		{"sort_existing_copy", "sample.vcf", "vcf/sort", []byte(unsortedVCF), &existingCopy, true},
		{"index_vcf", "sample.vcf.gz", "vcf/index", buildServerTestBGZF(t, []byte(vcf)), nil, false},
		{"sort_reads", "sample.bam", "reads/sort", buildServerTestBAM(t, "@HD\tVN:1.6\tSO:unsorted\n@SQ\tSN:1\tLN:1000\n"), nil, false},
		{"index_reads", "sample.bam", "reads/index", buildServerTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:1\tLN:1000\n"), nil, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			root := realServerTempDir(t)
			folder := filepath.Join(root, "Alice")
			if err := os.Mkdir(folder, 0755); err != nil {
				t.Fatal(err)
			}
			path := filepath.Join(folder, tc.filename)
			if err := os.WriteFile(path, tc.content, 0644); err != nil {
				t.Fatal(err)
			}
			opts := library.Options{AllowedRoots: []string{root}, RegistryPath: filepath.Join(realServerTempDir(t), "library.json")}
			if tc.fileScoped {
				opts.MyGenomesRoot = root
				opts.AllowedRoots = []string{path}
			}
			svc := library.NewService(opts)
			_, client, base, _, _ := setupP4S4ServerWithRemote(t, Config{NativeLibrary: svc, PreflightAllowed: opts.AllowedRoots})
			response, raw := doJSONString(t, client, http.MethodGet, base+"/v1/library?include_unlisted=1", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
			if response.StatusCode != http.StatusOK {
				t.Fatalf("GET library=%d %s", response.StatusCode, raw)
			}
			if err := validateAgainstSchemaDef(defs, "Library", decodeJSONUseNumber(t, json.RawMessage(raw))); err != nil {
				t.Fatalf("GET schema: %v", err)
			}
			var inventory library.Library
			if err := json.Unmarshal([]byte(raw), &inventory); err != nil {
				t.Fatal(err)
			}
			if len(inventory.People) != 1 || len(inventory.People[0].Files) != 1 {
				t.Fatalf("inventory=%+v", inventory)
			}
			readiness := inventory.People[0].Files[0].Readiness
			if readiness == nil || len(readiness.Repairs) != 1 {
				t.Fatalf("readiness=%+v", readiness)
			}
			if readiness.QuickCompress != (tc.op == "vcf/compress" && *tc.newCopy) ||
				readiness.QuickSort != (tc.op == "vcf/sort" && *tc.newCopy) {
				t.Fatalf("unexpected quick-repair flags: %+v", readiness)
			}
			for _, repair := range readiness.Repairs {
				value := decodeJSONUseNumber(t, repair)
				hint := value.(map[string]any)
				if hint["op"] != tc.op || hint["path"] != path {
					t.Fatalf("repair=%+v, want %s for %s", hint, tc.op, path)
				}
				params := hint["params"].(map[string]any)
				if params["input"] != path {
					t.Fatalf("params=%+v", params)
				}
				if tc.newCopy != nil && params["new_copy"] != *tc.newCopy {
					t.Fatalf("params=%+v, want new_copy=%v", params, *tc.newCopy)
				}
				if tc.newCopy == nil {
					if _, present := params["new_copy"]; present {
						t.Fatalf("unexpected copy mode: %+v", params)
					}
				}
				if err := validateAgainstSchemaDef(defs, "RepairHint", value); err != nil {
					t.Fatalf("real repair schema: %v", err)
				}
			}
		})
	}
}

func TestLibraryReadinessSchemaKeepsRepairHintsOpen(t *testing.T) {
	defs := loadServerResponsesSchemaDefs(t)
	for _, tc := range []struct {
		name, definition string
		value            any
		valid            bool
	}{
		{"open_nested_extra", "RepairHint", map[string]any{"op": "vcf/compress", "path": "a", "params": map[string]any{"input": "a", "new_copy": false}, "extra": map[string]any{"nested": []any{nil, false, 3}}}, true},
		{"malformed_params", "RepairHint", map[string]any{"op": "vcf/compress", "path": "a", "params": map[string]any{"new_copy": 3}}, false},
		{"closed_envelope", "LibraryReadiness", map[string]any{"extra": map[string]any{"nested": nil}}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			err := validateAgainstSchemaDef(defs, tc.definition, decodeJSONUseNumber(t, tc.value))
			if (err == nil) != tc.valid {
				t.Fatalf("valid=%v, error=%v", tc.valid, err)
			}
		})
	}
}
