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
	root := t.TempDir()
	folder := filepath.Join(root, "Alice")
	if err := os.Mkdir(folder, 0755); err != nil {
		t.Fatal(err)
	}
	vcf := "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t2\t.\tA\tG\t.\tPASS\t.\n"
	if err := os.WriteFile(filepath.Join(folder, "sample.vcf"), []byte(vcf), 0644); err != nil {
		t.Fatal(err)
	}
	svc := library.NewService(library.Options{AllowedRoots: []string{root}, RegistryPath: filepath.Join(t.TempDir(), "library.json")})
	_, client, base, _, _ := setupP4S4ServerWithRemote(t, Config{NativeLibrary: svc, PreflightAllowed: []string{root}})
	response, raw := doJSONString(t, client, http.MethodGet, base+"/v1/library?include_unlisted=1", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if response.StatusCode != http.StatusOK {
		t.Fatalf("GET library=%d %s", response.StatusCode, raw)
	}
	defs := loadServerResponsesSchemaDefs(t)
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
	if readiness == nil || !readiness.QuickCompress || len(readiness.Repairs) != 1 {
		t.Fatalf("readiness=%+v", readiness)
	}
	for _, repair := range readiness.Repairs {
		if err := validateAgainstSchemaDef(defs, "RepairHint", decodeJSONUseNumber(t, repair)); err != nil {
			t.Fatalf("real repair schema: %v", err)
		}
	}
	if err := validateAgainstSchemaDef(defs, "RepairHint", decodeJSONUseNumber(t, map[string]any{"op": "vcf/compress", "path": "a", "params": map[string]any{"new_copy": 3}})); err == nil {
		t.Fatal("malformed repair passed")
	}
}
