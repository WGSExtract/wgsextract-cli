package server

import (
	"net/http"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func TestNativeBrowseRejectsMalformedQuery(t *testing.T) {
	_, client, base, _, _, _, _ := setupNativeLibraryHTTPServer(t, false)
	resp, raw := doJSONString(t, client, http.MethodGet, base+"/v1/browse?bad=%ZZ", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("malformed query: %d %s", resp.StatusCode, raw)
	}
}
