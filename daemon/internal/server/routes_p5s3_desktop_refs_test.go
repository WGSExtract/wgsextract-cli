package server

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
)

func TestReferenceFolderCreationUsesValidatedWorkspace(t *testing.T) {
	dir := t.TempDir()
	workspace := filepath.Join(dir, "workspace")
	if err := os.Mkdir(workspace, 0o755); err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{WorkspaceDir: workspace, APIToken: testDesktopToken})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	path := filepath.Join(workspace, "references")
	targets := srv.localRefFolderTargets([]refFolderInfo{{path: path, allowed: true}})
	if targets == nil {
		t.Fatal("expected a valid reference folder")
	}
	defer targets.root.Close()
	original := filepath.Join(dir, "original")
	if err := os.Rename(workspace, original); err != nil {
		const sharingViolation = syscall.Errno(32)
		if runtime.GOOS == "windows" && (os.IsPermission(err) || errors.Is(err, sharingViolation)) {
			// The open handle prevents replacement. Creation must still work.
			if err := targets.create(); err != nil {
				t.Fatal(err)
			}
			if info, err := os.Stat(path); err != nil || !info.IsDir() {
				t.Fatalf("missing reference folder in pinned workspace: %v", err)
			}
			return
		}
		t.Fatal(err)
	}
	if err := os.Mkdir(workspace, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := targets.create(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("created a folder in the replacement workspace")
	}
	if _, err := os.Stat(filepath.Join(original, "references")); err != nil {
		t.Fatal(err)
	}
}

func TestP5S3_DocsCertificationAndGeneIobioRoutes(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	appSettingsFile := filepath.Join(tmp, "settings.json")
	classicDist := filepath.Join(tmp, "dist")
	if err := os.MkdirAll(filepath.Join(classicDist, "shared", "generated"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(
		filepath.Join(classicDist, "shared", "generated", "command-certifications.js"),
		[]byte("export const commandCertifications = {\n  \"reads convert\": \"Validated\",\n  \"lookup gene\": \"Tested\"\n};\n"),
		0o644,
	); err != nil {
		t.Fatal(err)
	}

	var openedMu sync.Mutex
	var openedURLs []string
	launcher := func(_ context.Context, cmd opener.Command, _ opener.Options) error {
		openedMu.Lock()
		openedURLs = append(openedURLs, strings.Join(cmd.Args, " "))
		openedMu.Unlock()
		return nil
	}

	fastCrypto := fastTestPasswordCrypto()
	pwHash, err := fastCrypto.HashPassword("p5s3-remote-pw")
	if err != nil {
		t.Fatal(err)
	}

	srv, err := New(Config{
		APIToken:            testDesktopToken,
		ClassicDistDir:      classicDist,
		AppSettingsFilePath: appSettingsFile,
		OpenerLauncher:      launcher,
		RemotePasswordHash:  pwHash,
		PasswordCrypto:      &fastCrypto,
		DetectNetworkCost:   func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	remoteTS := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		srv.Handler().ServeHTTP(w, auth.WithRemoteListener(r))
	}))
	defer remoteTS.Close()

	loginResp, _ := doJSON(t, ts.Client(), http.MethodPost, remoteTS.URL+"/api/remote-access/login",
		map[string]any{"password": "p5s3-remote-pw"}, nil)
	if loginResp.StatusCode != http.StatusOK || len(loginResp.Cookies()) == 0 {
		t.Fatalf("remote login failed: status=%d", loginResp.StatusCode)
	}
	remoteHdr := map[string]string{"Cookie": loginResp.Cookies()[0].Name + "=" + loginResp.Cookies()[0].Value}

	type docsURLReq struct {
		URL string `json:"url"`
	}
	// 1. Network consent pending -> 403 on certification, iobio, and sample-derived lineage links (#2652),
	// while exact shipped static docs URLs remain directly openable on local desktop.
	for _, route := range []string{"/api/certification/open", "/api/gene/iobio/open"} {
		resp, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+route, docsURLReq{URL: "https://www.ncbi.nlm.nih.gov/clinvar/"}, desktopHdr)
		if resp.StatusCode != http.StatusForbidden {
			t.Fatalf("%s with pending consent: got %d, want 403", route, resp.StatusCode)
		}
	}
	for _, lineageURL := range []string{
		"https://www.yfull.com/tree/R-M269/",
		"https://hras.yseq.net/?dna_type=y&hg=R-M269",
		"https://discover.familytreedna.com/y-dna/R-M269/classic",
	} {
		for _, route := range []string{"/api/next/docs/link", "/api/docs/open"} {
			resp, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+route, docsURLReq{URL: lineageURL}, desktopHdr)
			if resp.StatusCode != http.StatusForbidden {
				t.Fatalf("%s(%q) with pending consent: got %d, want 403", route, lineageURL, resp.StatusCode)
			}
		}
	}
	for _, staticURL := range []string{
		"https://www.ncbi.nlm.nih.gov/clinvar/",
		"https://wgse.bio/wgsextract-cli/install.html",
		"https://wgse.bio/wgsextract-cli/docs/error-codes.html#missing_reference",
	} {
		r, body := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/docs/link", docsURLReq{URL: staticURL}, desktopHdr)
		if r.StatusCode != http.StatusOK || body["href"] != staticURL {
			t.Fatalf("/api/next/docs/link(%q) with pending consent: status=%d body=%v", staticURL, r.StatusCode, body)
		}
		if r2, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/docs/open", docsURLReq{URL: staticURL}, desktopHdr); r2.StatusCode != http.StatusOK {
			t.Fatalf("/api/docs/open(%q) with pending consent: got %d, want 200", staticURL, r2.StatusCode)
		}
	}

	// Accept network consent in "full" mode.
	resp, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/network-settings",
		map[string]any{"consent": "accepted", "mode": "full"}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("save network settings failed: %d", resp.StatusCode)
	}

	// 2. /api/next/docs/link accepts diagnostic, learn, YFull, HRAS, and FTDNA URLs on desktop; remote sessions are forbidden.
	validURLs := []string{
		"https://wgse.bio/wgsextract-cli/docs/error-codes.html#missing_reference",
		"https://www.ncbi.nlm.nih.gov/clinvar/",
		"https://www.yfull.com/tree/R-M269/",
		"https://www.yfull.com/mtree/H1a1/",
		"https://hras.yseq.net/?dna_type=y&hg=R-M269",
		"https://discover.familytreedna.com/y-dna/R-M269/classic",
	}
	for _, u := range validURLs {
		r, body := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/docs/link", map[string]any{"url": u}, desktopHdr)
		if r.StatusCode != http.StatusOK || body["href"] != u {
			t.Fatalf("/api/next/docs/link(%q): status=%d body=%v", u, r.StatusCode, body)
		}
	}
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, remoteTS.URL+"/api/next/docs/link",
		map[string]any{"url": "https://www.ncbi.nlm.nih.gov/clinvar/"}, remoteHdr); r.StatusCode != http.StatusForbidden {
		t.Fatalf("remote /api/next/docs/link: got %d, want 403", r.StatusCode)
	}

	// Rejects untrusted, non-canonical, or unknown haplogroup URLs.
	invalidURLs := []string{
		"https://evil.example/phish",
		"https://wgse.bio/wgsextract-cli/docs/error-codes.html#BAD-CODE",
		"https://www.yfull.com/tree/unknown/",
		"https://www.yfull.com/tree/R-M269/?extra=1",
		"https://hras.yseq.net/?dna_type=y&hg=R-M269&evil=1",
		"https://user:pass@www.yfull.com/tree/R-M269/",
	}
	for _, u := range invalidURLs {
		r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/docs/link", map[string]any{"url": u}, desktopHdr)
		if r.StatusCode != http.StatusBadRequest {
			t.Fatalf("/api/next/docs/link invalid(%q): got %d, want 400", u, r.StatusCode)
		}
	}

	// 3. /api/docs/open refuses remote sessions and opens valid URLs locally.
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, remoteTS.URL+"/api/docs/open",
		map[string]any{"url": "https://www.ncbi.nlm.nih.gov/clinvar/"}, remoteHdr); r.StatusCode != http.StatusForbidden {
		t.Fatalf("remote /api/docs/open: got %d, want 403", r.StatusCode)
	}
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/docs/open",
		map[string]any{"url": "https://www.ncbi.nlm.nih.gov/clinvar/"}, desktopHdr); r.StatusCode != http.StatusOK {
		t.Fatalf("local /api/docs/open: got %d, want 200", r.StatusCode)
	}

	// 4. /api/certification/open validates against shared/generated/command-certifications.js.
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/certification/open",
		map[string]any{"command": "no such command"}, desktopHdr); r.StatusCode != http.StatusNotFound {
		t.Fatalf("unknown certification command: got %d, want 404", r.StatusCode)
	}
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/certification/open",
		map[string]any{"command": "reads convert"}, desktopHdr); r.StatusCode != http.StatusOK {
		t.Fatalf("known certification command: got %d, want 200", r.StatusCode)
	}

	// 5. /api/gene/iobio/open enforces consentVersion=2, valid gene/build, and never records gene in settings.json.
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/gene/iobio/open",
		map[string]any{"consentVersion": 1, "gene": "BRCA1", "build": "hg38"}, desktopHdr); r.StatusCode != http.StatusForbidden {
		t.Fatalf("stale consentVersion: got %d, want 403", r.StatusCode)
	}
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/gene/iobio/open",
		map[string]any{"consentVersion": 2, "gene": "BRCA1", "build": "chm13"}, desktopHdr); r.StatusCode != http.StatusBadRequest {
		t.Fatalf("unsupported build: got %d, want 400", r.StatusCode)
	}
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/gene/iobio/open",
		map[string]any{"consentVersion": 2, "gene": "BRCA1", "build": "hg38"}, desktopHdr); r.StatusCode != http.StatusOK {
		t.Fatalf("valid gene.iobio open: got %d, want 200", r.StatusCode)
	}
	settingsRaw, err := os.ReadFile(appSettingsFile)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(settingsRaw), "BRCA1") {
		t.Fatalf("settings.json leaked gene symbol: %s", string(settingsRaw))
	}
	if !strings.Contains(string(settingsRaw), `"geneIobioConsent"`) {
		t.Fatalf("settings.json missing geneIobioConsent: %s", string(settingsRaw))
	}

	openedMu.Lock()
	defer openedMu.Unlock()
	if len(openedURLs) != 6 {
		t.Fatalf("expected 6 opened URLs, got %v", openedURLs)
	}
	if openedURLs[4] != "https://wgse.bio/wgsextract-cli/certification.html#command-reads-convert" {
		t.Fatalf("unexpected certification URL: %s", openedURLs[4])
	}
	if openedURLs[5] != "https://gene.iobio.io/?build=GRCh38&gene=BRCA1" {
		t.Fatalf("unexpected gene.iobio URL: %s", openedURLs[5])
	}
}

func TestP5S3_GenePagePrerequisitesProblemReportAndJobsResultCard(t *testing.T) {
	t.Parallel()
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell script fixture")
	}
	tmp := t.TempDir()
	bundleDir := filepath.Join(tmp, "bundle")
	scriptsDir := filepath.Join(bundleDir, "scripts")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	vcfPath := filepath.Join(tmp, "sample.vcf.gz")
	if err := os.WriteFile(vcfPath, []byte("vcf"), 0o644); err != nil {
		t.Fatal(err)
	}
	exportPath := filepath.Join(tmp, "brca1_variants.tsv")
	if err := os.WriteFile(exportPath, []byte("chrom\tpos\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	cardPath := filepath.Join(tmp, "run.card.html")
	cardBody := []byte("<h1>Coverage Card</h1>")
	hFP := sha256.New()
	fmt.Fprintf(hFP, "wgse-fp1\x00%d\x00", len(cardBody))
	hFP.Write(cardBody)
	cardFP := "wgse-fp1:" + hex.EncodeToString(hFP.Sum(nil))
	if err := os.WriteFile(cardPath, cardBody, 0o644); err != nil {
		t.Fatal(err)
	}

	wrapper := filepath.Join(scriptsDir, "run-wgsextract.sh")
	wrapperBody := `#!/bin/sh
if [ "$1" = "lookup" ] && [ "$2" = "gene" ]; then
  cat <<'EOF'
{"schema":"wgsextract.result/1","command":"lookup gene","status":"ok","exit_code":0,"outputs":[{"role":"variant_table","path":"` + exportPath + `","metrics":{"rows":7}}],"details":{"schema":"wgsextract.gene/1","build":"hg38","gene":{"symbol":"BRCA1","chrom":"chr17","start":43044295,"end":43170245,"locus":"chr17:43044295-43170245","source":"refseq"},"transcripts":{"source":"refseq","items":[{"accession":"NM_007294","strand":"-","start":43044295,"end":43170245,"cds_start":43045677,"cds_end":43124096,"exons":[[43044295,43045802]]}]},"variants":{"status":"ok","file":"` + vcfPath + `","annotations":["clinvar"],"provenance":[{"annotation":"clinvar","header":["##INFO"]}],"rare_af":0.01,"acmg_disclaimer":"Info only","rows":[{"chrom":"chr17","pos":43050000,"filters":["clinvar_plp"]}],"total":1,"truncated":false},"coverage":{"status":"missing"},"notices":[]}}
EOF
  exit 0
fi
if [ "$1" = "tools" ] && [ "$2" = "needs" ]; then
  echo '{"missing":[{"id":"clinvar","kind":"annotation","name":"ClinVar","installArguments":["install-clinvar"]}]}'
  exit 0
fi
if [ "$1" = "install-clinvar" ]; then
  echo "installed clinvar"
  exit 0
fi
if [ "$1" = "report-issue" ]; then
  cat <<'EOF'
{"schema":"wgsextract.result/1","status":"ok","details":{"title":"Crash on CRAM","diagnostics":"OS: Linux","description":"It failed","url":"https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml&title=Crash+on+CRAM&diagnostics=OS%3A+Linux&what-happened=It+failed"}}
EOF
  exit 0
fi
if [ "$1" = "run-card" ]; then
  cat <<'EOF'
{"schema":"wgsextract.result/1","command":"run-card","status":"ok","exit_code":0,"outputs":[{"role":"result_card","path":"` + cardPath + `","fingerprint":"` + cardFP + `"}]}
EOF
  exit 0
fi
echo "unexpected: $*" >&2
exit 2
`
	if err := os.WriteFile(wrapper, []byte(wrapperBody), 0o755); err != nil {
		t.Fatal(err)
	}

	manifest := map[string]any{
		"id":          "wgs-extract",
		"displayName": "WGS Extract",
		"summary":     "Fixture",
		"resultDocument": map[string]any{
			"format":      "wgsextract.result/1",
			"executables": []any{"{{bundleRoot}}/scripts/run-wgsextract.sh"},
		},
		"prerequisites": map[string]any{
			"command": map[string]any{
				"executable": "{{bundleRoot}}/scripts/run-wgsextract.sh",
				"arguments":  []any{"tools", "needs", "--report-json", "--"},
			},
			"executables": map[string]any{
				"{{bundleRoot}}/scripts/run-wgsextract.sh": []any{},
			},
		},
		"pages": []any{
			map[string]any{
				"id":      "main",
				"title":   "Main",
				"summary": "Main",
				"sections": []any{
					map[string]any{
						"id": "sec",
						"actions": []any{
							map[string]any{
								"id":         "make-card",
								"title":      "Make Card",
								"resultCard": true,
								"command": map[string]any{
									"executable": "{{bundleRoot}}/scripts/run-wgsextract.sh",
									"arguments":  []any{"run-card"},
								},
							},
						},
					},
				},
			},
		},
	}
	mRaw, _ := json.Marshal(manifest)
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), mRaw, 0o644); err != nil {
		t.Fatal(err)
	}

	var opened []string
	appSettingsFile := filepath.Join(tmp, "settings.json")
	srv, err := New(Config{
		APIToken:            testDesktopToken,
		BundleRoot:          bundleDir,
		WorkspaceDir:        tmp,
		AppSettingsFilePath: appSettingsFile,
		DetectNetworkCost:   func() string { return "unconstrained" },
		OpenerLauncher: func(_ context.Context, cmd opener.Command, _ opener.Options) error {
			opened = append(opened, strings.Join(cmd.Args, " "))
			return nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	// Accept network consent.
	doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/network-settings",
		map[string]any{"consent": "accepted", "mode": "full"}, hdr)

	// 1. /api/gene/open validation & successful parse + export authorization.
	r, body := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/gene/open", map[string]any{"gene": "!!!bad"}, hdr)
	if r.StatusCode != http.StatusOK || body["problem"] != "invalidGene" {
		t.Fatalf("invalidGene: status=%d body=%v", r.StatusCode, body)
	}
	r, body = doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/gene/open",
		map[string]any{"gene": "BRCA1", "export": "clinvar-plp"}, hdr)
	if r.StatusCode != http.StatusOK || body["problem"] != "exportNeedsVcf" {
		t.Fatalf("exportNeedsVcf: status=%d body=%v", r.StatusCode, body)
	}
	r, body = doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/gene/open",
		map[string]any{"gene": "BRCA1", "vcf": vcfPath, "export": "clinvar-plp"}, hdr)
	if r.StatusCode != http.StatusOK || body["exportPath"] != exportPath || body["exportRows"] != float64(7) {
		t.Fatalf("valid /api/gene/open: status=%d body=%v", r.StatusCode, body)
	}
	docMap, _ := body["document"].(map[string]any)
	if docMap["build"] != "hg38" {
		t.Fatalf("unexpected gene document: %v", docMap)
	}
	// Verify parseGeneDocument preserves optional coverage.ploidy for haploid loci (#2930).
	haploidParsed, err := parseGeneDocument(map[string]any{
		"schema":      "wgsextract.gene/1",
		"build":       "hg38",
		"gene":        map[string]any{"symbol": "SRY", "chrom": "chrY", "start": float64(2786855), "end": float64(2787682), "locus": "chrY:2786855-2787682"},
		"transcripts": map[string]any{"items": []any{}},
		"variants":    map[string]any{"status": "missing"},
		"coverage": map[string]any{
			"status":    "ok",
			"threshold": float64(5),
			"ploidy":    "haploid",
			"gene":      map[string]any{"mean": float64(23), "min": float64(6), "callable_fraction": float64(1)},
			"bins":      []any{},
			"exons":     []any{},
		},
		"notices": []any{},
	})
	if err != nil {
		t.Fatalf("parseGeneDocument haploid: %v", err)
	}
	covMap, _ := haploidParsed["coverage"].(map[string]any)
	if covMap["ploidy"] != "haploid" || covMap["threshold"] != float64(5) {
		t.Fatalf("expected coverage.ploidy=haploid and threshold=5, got %v", covMap)
	}
	mixedParsed, err := parseGeneDocument(map[string]any{
		"schema":      "wgsextract.gene/1",
		"build":       "hg38",
		"gene":        map[string]any{"symbol": "XG", "chrom": "chrX", "start": float64(2752040), "end": float64(2816500), "locus": "chrX:2752040-2816500"},
		"transcripts": map[string]any{"items": []any{}},
		"variants":    map[string]any{"status": "missing"},
		"coverage": map[string]any{
			"status":            "ok",
			"threshold":         float64(10),
			"ploidy":            "mixed",
			"haploid_threshold": float64(5),
			"gene":              map[string]any{"mean": float64(6), "min": float64(6), "callable_fraction": float64(0.5433)},
			"bins":              []any{},
			"exons":             []any{},
		},
		"notices": []any{},
	})
	if err != nil {
		t.Fatalf("parseGeneDocument mixed: %v", err)
	}
	mixedCov, _ := mixedParsed["coverage"].(map[string]any)
	if mixedCov["ploidy"] != "mixed" || mixedCov["threshold"] != float64(10) || mixedCov["haploidThreshold"] != float64(5) {
		t.Fatalf("expected mixed ploidy with threshold=10 and haploidThreshold=5, got %v", mixedCov)
	}
	// Exported TSV must be remembered for /api/result/open!
	r, _ = doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/result/open", map[string]any{"path": exportPath}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("expected exported gene TSV to be authorized for /api/result/open, got %d", r.StatusCode)
	}

	// 2. /api/gene/prerequisites and /api/prerequisites.
	r, body = doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/gene/prerequisites",
		map[string]any{"gene": "BRCA1", "vcf": vcfPath}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("/api/gene/prerequisites: %d %v", r.StatusCode, body)
	}
	if list, _ := body["missing"].([]any); len(list) != 1 {
		t.Fatalf("expected 1 missing prerequisite, got %v", body)
	}
	r, body = doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/prerequisites",
		map[string]any{"action": map[string]any{"pageID": "main", "sectionID": "sec", "actionID": "make-card"}}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("/api/prerequisites: %d %v", r.StatusCode, body)
	}

	// 3. /api/next/problem-report/preview and single-use /api/next/problem-report/open.
	r, preview := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/problem-report/preview",
		map[string]any{"title": "Crash on CRAM", "log-lines": 50}, hdr)
	if r.StatusCode != http.StatusOK || preview["title"] != "Crash on CRAM" || preview["shortened"] != false {
		t.Fatalf("problem-report preview failed: %d %v", r.StatusCode, preview)
	}
	draftID, _ := preview["id"].(string)
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/problem-report/open",
		map[string]any{"id": draftID, "confirmed": false}, hdr); r.StatusCode != http.StatusBadRequest {
		t.Fatalf("unconfirmed problem-report open: got %d, want 400", r.StatusCode)
	}
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/problem-report/open",
		map[string]any{"id": draftID, "confirmed": true}, hdr); r.StatusCode != http.StatusOK {
		t.Fatalf("confirmed problem-report open: got %d, want 200", r.StatusCode)
	}
	// Replay must fail with 409.
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/problem-report/open",
		map[string]any{"id": draftID, "confirmed": true}, hdr); r.StatusCode != http.StatusConflict {
		t.Fatalf("replayed problem-report open: got %d, want 409", r.StatusCode)
	}

	// 4. /api/run/stream persists verified savedResultCard & /api/jobs/result-card serves it until tampered.
	runReqBody, _ := json.Marshal(map[string]any{
		"action": map[string]any{"pageID": "main", "sectionID": "sec", "actionID": "make-card"},
	})
	req, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/run/stream", strings.NewReader(string(runReqBody)))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	streamResp, err := ts.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	var historyCardID string
	dec := json.NewDecoder(streamResp.Body)
	for dec.More() {
		var ev map[string]any
		if err := dec.Decode(&ev); err != nil {
			break
		}
		if ev["type"] == "complete" {
			if resMap, ok := ev["result"].(map[string]any); ok {
				historyCardID, _ = resMap["historyCardID"].(string)
			}
		}
	}
	_ = streamResp.Body.Close()
	if historyCardID == "" {
		t.Fatal("expected /api/run/stream complete event to include historyCardID")
	}

	r, cardResp := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/jobs/result-card",
		map[string]any{"id": historyCardID}, hdr)
	if r.StatusCode != http.StatusOK || cardResp["html"] != string(cardBody) {
		t.Fatalf("/api/jobs/result-card: status=%d body=%v", r.StatusCode, cardResp)
	}

	// Tampering with the saved card file on disk must fail closed with 404.
	if err := os.WriteFile(cardPath, []byte("<h1>Tampered</h1>"), 0o644); err != nil {
		t.Fatal(err)
	}
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/jobs/result-card",
		map[string]any{"id": historyCardID}, hdr); r.StatusCode != http.StatusNotFound {
		t.Fatalf("tampered /api/jobs/result-card: got %d, want 404", r.StatusCode)
	}
}

func TestP5S3_NextReferencesNativeParity(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	workspace := filepath.Join(tmp, "ws")
	if err := os.MkdirAll(workspace, 0o755); err != nil {
		t.Fatal(err)
	}
	refLib := filepath.Join(workspace, "reference")
	genomesDir := filepath.Join(refLib, "genomes")
	ancestryFile := filepath.Join(refLib, "ancestry", ancestryFilename)
	testGenomeDir := filepath.Join(workspace, "mygenomes", "test-genome")
	vepDir := filepath.Join(refLib, "vep")
	planDigest := strings.Repeat("b", 64)
	deleteExpected := strings.Repeat("c", 64)

	var (
		refLibExistsMu sync.Mutex
		refLibExists   = false
		ancInstalled   = false
	)

	spawner := &recordingWorkerSpawner{
		handler: func(req map[string]any) map[string]any {
			op, _ := req["op"].(string)
			refLibExistsMu.Lock()
			exists := refLibExists
			ancInst := ancInstalled
			refLibExistsMu.Unlock()
			switch op {
			case "ref/status":
				return map[string]any{
					"status": "ok",
					"details": map[string]any{
						"referenceLibrary":       map[string]any{"path": refLib, "exists": exists, "allowed": true},
						"referenceGenomeLibrary": map[string]any{"path": genomesDir, "available": exists, "allowed": true},
						"genomes": []any{
							map[string]any{"name": "hs37d5.fa.gz", "indexing": false},
							map[string]any{"name": "busy.fa.gz", "indexing": true},
						},
						"ancestry":   map[string]any{"file": ancestryFile, "installed": ancInst},
						"testGenome": map[string]any{"path": testGenomeDir, "status": "installed"},
						"vepCache":   map[string]any{"path": vepDir},
					},
				}
			case "ref/list":
				return map[string]any{"status": "ok", "details": map[string]any{"catalog": []any{"hs37d5"}}}
			case "library/examples/list", "library/examples/remove":
				if reqParams, _ := req["params"].(map[string]any); reqParams["test_genome"] == true {
					return map[string]any{"status": "ok", "details": map[string]any{"ok": true}}
				}
				return map[string]any{"status": "ok", "details": map[string]any{"examples": []any{"chrM"}}}
			case "ref/remove":
				return map[string]any{"status": "ok", "details": map[string]any{"removed": "hs37d5"}}
			default:
				return map[string]any{"status": "ok", "details": map[string]any{"op": op}}
			}
		},
	}

	pref := &stubParityPreflight{
		downloadReviewPlan: &jobs.DownloadRerun{
			Kind:          "public-download",
			Plan:          planDigest,
			Origins:       []string{"https://ftp.ncbi.nlm.nih.gov"},
			Files:         []string{"hs37d5.fa.gz"},
			Folders:       []string{genomesDir},
			DownloadBytes: new(float64(1024)),
		},
		downloadSub: &jobs.PreparedSubmission{
			Op:     "ref/get",
			Kind:   jobs.KindJob,
			Params: map[string]any{"genome": "hs37d5"},
		},
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir:           filepath.Join(tmp, "jobs"),
		Allowed:           []string{workspace},
		Spawner:           spawner,
		ServerActivityDir: filepath.Join(tmp, "activity"),
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	fastCrypto := fastTestPasswordCrypto()
	pwHash, err := fastCrypto.HashPassword("refs-remote-pw")
	if err != nil {
		t.Fatal(err)
	}
	appSettings := filepath.Join(tmp, "settings.json")

	srv, err := New(Config{
		APIToken:              testDesktopToken,
		WorkspaceDir:          workspace,
		AppSettingsFilePath:   appSettings,
		NativeJobManager:      mgr,
		PreflightEvaluator:    pref,
		PreflightAllowed:      []string{workspace},
		AllowDestructive:      true,
		AllowReferenceRemoval: true,
		RemotePasswordHash:    pwHash,
		PasswordCrypto:        &fastCrypto,
		DetectNetworkCost:     func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	remoteTS := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		srv.Handler().ServeHTTP(w, auth.WithRemoteListener(r))
	}))
	defer remoteTS.Close()
	loginResp, _ := doJSON(t, ts.Client(), http.MethodPost, remoteTS.URL+"/api/remote-access/login",
		map[string]any{"password": "refs-remote-pw"}, nil)
	remoteHdr := map[string]string{"Cookie": loginResp.Cookies()[0].Name + "=" + loginResp.Cookies()[0].Value}

	// Accept network consent in "full" mode.
	doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/network-settings",
		map[string]any{"consent": "accepted", "mode": "full"}, hdr)

	// 1. /api/next/references reports missing folders in setup state, then /folders/create creates them.
	r, refs := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references", map[string]any{}, hdr)
	if r.StatusCode != http.StatusOK || refs["downloadsAvailable"] != true {
		t.Fatalf("/api/next/references: %d %v", r.StatusCode, refs)
	}
	folders, _ := refs["folders"].(map[string]any)
	if folders["state"] != "setup" || folders["canCreate"] != true {
		t.Fatalf("expected setup folders, got %v", folders)
	}
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/folders/create",
		map[string]any{"confirmed": true, "expected": []any{refLib, genomesDir}}, hdr); r.StatusCode != http.StatusOK {
		t.Fatalf("/folders/create: %d", r.StatusCode)
	}
	if _, err := os.Stat(genomesDir); err != nil {
		t.Fatalf("expected genomesDir to be created: %v", err)
	}

	refLibExistsMu.Lock()
	refLibExists = true
	refLibExistsMu.Unlock()

	// Remote session is forbidden from POST /api/next/references (read-only remote allow-list).
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, remoteTS.URL+"/api/next/references", map[string]any{}, remoteHdr); r.StatusCode != http.StatusForbidden {
		t.Fatalf("remote /api/next/references: got %d, want 403", r.StatusCode)
	}

	// 2. /api/next/references/examples.
	r, ex := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/examples", map[string]any{}, hdr)
	if r.StatusCode != http.StatusOK || ex["downloadsAvailable"] != true || ex["resourceRemovalAllowed"] != true {
		t.Fatalf("/examples: %d %v", r.StatusCode, ex)
	}

	// 3. /api/next/references/download: review -> single-use approval launch -> replay re-consents.
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, remoteTS.URL+"/api/next/references/download",
		map[string]any{"kind": "resource", "id": "clinvar"}, remoteHdr); r.StatusCode != http.StatusForbidden {
		t.Fatalf("remote local-only download: got %d, want 403", r.StatusCode)
	}
	r, rev := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/download",
		map[string]any{"kind": "reference", "id": "hs37d5"}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("download review: %d %v", r.StatusCode, rev)
	}
	consent, _ := rev["consent"].(map[string]any)
	ticket, _ := consent["approval"].(string)
	if ticket == "" || consent["mode"] != "full" {
		t.Fatalf("expected consent approval ticket, got %v", rev)
	}
	r, launched := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/download",
		map[string]any{"kind": "reference", "id": "hs37d5", "approval": ticket}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("download launch: %d %v", r.StatusCode, launched)
	}
	if jobMap, _ := launched["job"].(map[string]any); jobMap["id"] != ticket {
		t.Fatalf("expected job.id=%s, got %v", ticket, launched)
	}
	if _, werr := mgr.Wait(context.Background(), ticket, 5*time.Second); werr != nil {
		t.Fatalf("wait download job: %v", werr)
	}
	// Replay of consumed ticket returns a fresh consent disclosure instead of launching a duplicate job.
	r, replay := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/download",
		map[string]any{"kind": "reference", "id": "hs37d5", "approval": ticket}, hdr)
	if r.StatusCode != http.StatusOK || replay["consent"] == nil || replay["job"] != nil {
		t.Fatalf("expected replay to return consent, got %d %v", r.StatusCode, replay)
	}

	// Ancestry download review + already-installed check.
	r, ancRev := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/download",
		map[string]any{"kind": "ancestry", "id": "hgdp1kg-v1"}, hdr)
	if r.StatusCode != http.StatusOK || ancRev["consent"] == nil {
		t.Fatalf("ancestry review: %d %v", r.StatusCode, ancRev)
	}
	refLibExistsMu.Lock()
	ancInstalled = true
	refLibExistsMu.Unlock()
	r, ancDone := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/download",
		map[string]any{"kind": "ancestry", "id": "hgdp1kg-v1"}, hdr)
	if r.StatusCode != http.StatusOK || ancDone["installed"] != true {
		t.Fatalf("installed ancestry: %d %v", r.StatusCode, ancDone)
	}

	// 4. /api/next/references/resource: validation, test-genome verify, and remove.
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/resource",
		map[string]any{"resource": "gnomad", "action": "verify", "expected": refLib, "options": map[string]any{"release": "4.1", "build": "hg19"}}, hdr); r.StatusCode != http.StatusBadRequest {
		t.Fatalf("gnomad 4.1 + hg19: got %d, want 400", r.StatusCode)
	}
	r, tgCheck := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/resource",
		map[string]any{"resource": "test-genome", "action": "verify", "expected": testGenomeDir}, hdr)
	if r.StatusCode != http.StatusOK || tgCheck["checked"] == nil {
		t.Fatalf("test-genome verify: %d %v", r.StatusCode, tgCheck)
	}
	r, remRes := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/resource",
		map[string]any{"resource": "clinvar", "action": "remove", "confirmed": true, "expected": refLib}, hdr)
	if r.StatusCode != http.StatusOK || remRes["job"] == nil {
		t.Fatalf("clinvar remove: %d %v", r.StatusCode, remRes)
	}
	if remJob, _ := remRes["job"].(map[string]any); remJob != nil {
		if jid, _ := remJob["id"].(string); jid != "" {
			if _, werr := mgr.Wait(context.Background(), jid, 5*time.Second); werr != nil {
				t.Fatalf("wait resource remove job: %v", werr)
			}
		}
	}

	// 5. /api/next/references/check: rejects indexing genome and accepts ready genome.
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/check",
		map[string]any{"action": "verify", "file": "busy.fa.gz"}, hdr); r.StatusCode != http.StatusConflict {
		t.Fatalf("busy genome check: got %d, want 409", r.StatusCode)
	}
	r, chk := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/check",
		map[string]any{"action": "index", "file": "hs37d5.fa.gz", "aligner": "bwa-mem2"}, hdr)
	if r.StatusCode != http.StatusOK || chk["job"] == nil {
		t.Fatalf("valid genome check: %d %v", r.StatusCode, chk)
	}
	if chkJob, _ := chk["job"].(map[string]any); chkJob != nil {
		if jid, _ := chkJob["id"].(string); jid != "" {
			if _, werr := mgr.Wait(context.Background(), jid, 5*time.Second); werr != nil {
				t.Fatalf("wait check job: %v", werr)
			}
		}
	}
	for _, tc := range []struct {
		action       string
		wantSelector string
	}{
		{action: "verify", wantSelector: ""},
		{action: "count-ns", wantSelector: "count-ns"},
	} {
		r, chk := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/check",
			map[string]any{"action": tc.action, "file": "hs37d5.fa.gz"}, hdr)
		if r.StatusCode != http.StatusOK || chk["job"] == nil {
			t.Fatalf("genome %s check: %d %v", tc.action, r.StatusCode, chk)
		}
		chkJob, _ := chk["job"].(map[string]any)
		jid, _ := chkJob["id"].(string)
		snap, werr := mgr.Wait(context.Background(), jid, 5*time.Second)
		if werr != nil {
			t.Fatalf("wait %s job: %v", tc.action, werr)
		}
		view := snap.View(jobs.ViewOptions{})
		if view.Op != "ref/check" || view.RecipeSelector != tc.wantSelector {
			t.Fatalf("genome %s op=%q selector=%q, want ref/check %q", tc.action, view.Op, view.RecipeSelector, tc.wantSelector)
		}
	}

	// 6. /api/next/references/remove: rejects remote session & stale library, succeeds on match.
	if r, _ := doJSON(t, ts.Client(), http.MethodPost, remoteTS.URL+"/api/next/references/remove",
		map[string]any{"confirmed": true, "genome": "hs37d5", "library": refLib, "expected": deleteExpected}, remoteHdr); r.StatusCode != http.StatusForbidden {
		t.Fatalf("remote remove: got %d, want 403", r.StatusCode)
	}
	r, delRes := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/references/remove",
		map[string]any{"confirmed": true, "genome": "hs37d5", "library": refLib, "expected": deleteExpected}, hdr)
	if r.StatusCode != http.StatusOK || delRes["removed"] != "hs37d5" {
		t.Fatalf("valid reference remove: %d %v", r.StatusCode, delRes)
	}
}
