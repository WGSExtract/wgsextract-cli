package server_test

import (
	"bytes"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/server"
)

func TestCLIOnlyCatalogRegistryWriteFailure(t *testing.T) {
	base := realExternalServerTempDir(t)
	root := filepath.Join(base, "genomes")
	registry := filepath.Join(base, "state", "library.json")
	lib := library.NewService(library.Options{AllowedRoots: []string{root}, MyGenomesRoot: root, RegistryPath: registry})
	defer lib.Close()
	snapshot, err := lib.Snapshot(t.Context(), library.SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	created, err := lib.CreatePerson(t.Context(), library.CreatePersonRequest{Version: snapshot.Version, Name: "Before"})
	if err != nil {
		t.Fatal(err)
	}
	catalog := filepath.Join(root, "Before", library.GenomeConfigFileName)
	before, err := os.ReadFile(catalog)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(base, "state", ".library.json.lock"), 0700); err != nil {
		t.Fatal(err)
	}
	token, err := auth.GenerateAPIToken()
	if err != nil {
		t.Fatal(err)
	}
	srv, err := server.New(server.Config{APIToken: token, CLIOnly: true, NativeLibrary: lib})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	srv.SetListenPort(48201)
	body := fmt.Sprintf(`{"version":%q,"name":"After","note":""}`, created.Version)
	req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/v1/library/people/"+created.PersonID, strings.NewReader(body))
	req.RequestURI = req.URL.RequestURI()
	req.RemoteAddr = "127.0.0.1:12345"
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, req)
	if rec.Code < 400 || !strings.Contains(rec.Body.String(), "library.json") {
		t.Fatalf("expected registry lock refusal: %d %s", rec.Code, rec.Body)
	}
	if data, err := os.ReadFile(catalog); err != nil || !bytes.Equal(data, before) {
		t.Fatalf("failed CLI edit changed catalog: %s (%v)", data, err)
	}
}
