package server

import (
	"bufio"
	"compress/gzip"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

type geneSymbolCatalog struct {
	coding []string
	other  []string
}

var (
	geneCatalogMu        sync.Mutex
	cachedGeneCatalog    *geneSymbolCatalog
	cachedGeneCandidates []string
)

func (s *Server) handleGeneSuggest(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	q := strings.ToUpper(strings.TrimSpace(r.URL.Query().Get("q")))
	limit := 25
	if raw := strings.TrimSpace(r.URL.Query().Get("limit")); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil && n > 0 {
			if n > 50 {
				n = 50
			}
			limit = n
		}
	}
	if q == "" {
		writeJSON(w, http.StatusOK, map[string]any{"symbols": []string{}})
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	catalog := s.loadGeneSymbolCatalog(snap)
	matches := make([]string, 0, limit)
	appendPrefix := func(list []string) {
		if len(matches) >= limit || len(list) == 0 {
			return
		}
		idx := sort.SearchStrings(list, q)
		for i := idx; i < len(list) && len(matches) < limit; i++ {
			if !strings.HasPrefix(list[i], q) {
				break
			}
			matches = append(matches, list[i])
		}
	}
	appendPrefix(catalog.coding)
	appendPrefix(catalog.other)
	writeJSON(w, http.StatusOK, map[string]any{"symbols": matches})
}

func (s *Server) handleGeneFix(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	code, _ := body["code"].(string)
	annotation, _ := body["annotation"].(string)

	_, cfgFile := s.loadConfiguredOutputDir(snap.manifest, snap.bundleRoot)
	extraEnv := map[string]string{}
	if cfgFile != "" {
		extraEnv["WGSEXTRACT_GUI_CONFIG_PATH"] = cfgFile
	}
	script, err := runner.ResolvePlatformScriptPath(filepath.Join(snap.bundleRoot, "scripts", "run-wgsextract.sh"), snap.bundleRoot)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: err.Error()}, false)
		return
	}
	runStep := func(stepArgs []string) (string, map[string]any, *auth.HTTPError) {
		tmpDir, err := os.MkdirTemp("", "wgsextract-gene-fix-")
		if err != nil {
			return "", nil, &auth.HTTPError{Status: http.StatusInternalServerError, Message: err.Error()}
		}
		defer func() { _ = os.RemoveAll(tmpDir) }()
		resultPath := filepath.Join(tmpDir, "result.json")
		fullArgs := append(append([]string{}, stepArgs...), "--result-file", resultPath)
		procRes, err := s.pm.Run(r.Context(), script, fullArgs, runner.RunOptions{
			Cwd:            snap.bundleRoot,
			Env:            runner.MergeEnvironment(nil, runner.BundleEnvironment(snap.bundleRoot, s.activeWorkspaceDir(), s.cfg.AppSupportDir), s.classicCLIExtraEnv(r.Context(), extraEnv)),
			Timeout:        4 * time.Hour,
			MaxOutputBytes: 64 << 20,
			MaxErrorBytes:  64 << 10,
		})
		if err != nil {
			if r.Context().Err() != nil {
				return "", nil, nil
			}
			return "", nil, &auth.HTTPError{Status: http.StatusInternalServerError, Message: err.Error()}
		}
		var doc *runner.ResultDocument
		if rawRes, readErr := os.ReadFile(resultPath); readErr == nil {
			doc = runner.ParseResultDocumentText(string(rawRes), "wgsextract.result/1")
		}
		if doc == nil || doc.Status != "ok" {
			problem, message := classifyGeneFailure(doc, procRes.ExitCode, procRes.Stderr)
			return "", map[string]any{"problem": problem, "message": message}, nil
		}
		s.RememberResultPaths(snap.bundleRoot, doc.Paths()...)
		for _, out := range doc.Outputs {
			lower := strings.ToLower(out.Path)
			if strings.HasSuffix(lower, ".vcf.gz") || strings.HasSuffix(lower, ".vcf.bgz") || strings.HasSuffix(lower, ".vcf") || strings.HasSuffix(lower, ".bcf") {
				return out.Path, nil, nil
			}
		}
		return "", nil, nil
	}

	switch code {
	case "vcf_missing":
		alignment, prob, vherr := s.validateGeneLocalFile(body["alignment"], geneAlignmentRe, "unsupportedAlignment", snap.bundleRoot)
		if vherr != nil {
			writeHTTPError(w, vherr, false)
			return
		}
		if prob != nil {
			writeJSON(w, http.StatusOK, prob)
			return
		}
		if alignment == "" {
			writeJSON(w, http.StatusOK, map[string]any{"problem": "fileMissing", "fileName": "BAM/CRAM"})
			return
		}
		vcfPath, stepProb, stepErr := runStep([]string{"call", "all", "--input", alignment})
		if stepErr != nil {
			writeHTTPError(w, stepErr, false)
			return
		}
		if stepProb != nil {
			writeJSON(w, http.StatusOK, stepProb)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "vcfPath": vcfPath})
		return

	case "annotation_missing":
		vcf, prob, vherr := s.validateGeneLocalFile(body["vcf"], geneVCFRe, "unsupportedVcf", snap.bundleRoot)
		if vherr != nil {
			writeHTTPError(w, vherr, false)
			return
		}
		if prob != nil {
			writeJSON(w, http.StatusOK, prob)
			return
		}
		if vcf == "" {
			writeJSON(w, http.StatusOK, map[string]any{"problem": "fileMissing", "fileName": "VCF"})
			return
		}
		var args []string
		switch annotation {
		case "consequence":
			args = []string{"annotate", "vep", "--vcf-input", vcf}
		case "clinvar":
			args = []string{"annotate", "clinvar", "--vcf-input", vcf}
		case "gnomad":
			args = []string{"annotate", "gnomad", "--vcf-input", vcf}
		case "acmg":
			args = []string{"health", "acmg", "--vcf-input", vcf}
		default:
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Unsupported annotation fix.", Code: "usage"}, false)
			return
		}
		vcfPath, stepProb, stepErr := runStep(args)
		if stepErr != nil {
			writeHTTPError(w, stepErr, false)
			return
		}
		if stepProb != nil {
			writeJSON(w, http.StatusOK, stepProb)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "vcfPath": vcfPath})
		return

	case "all_missing":
		needVcf, _ := body["needVcf"].(bool)
		var currentVcf string
		if needVcf {
			alignment, prob, vherr := s.validateGeneLocalFile(body["alignment"], geneAlignmentRe, "unsupportedAlignment", snap.bundleRoot)
			if vherr != nil {
				writeHTTPError(w, vherr, false)
				return
			}
			if prob != nil {
				writeJSON(w, http.StatusOK, prob)
				return
			}
			if alignment == "" {
				writeJSON(w, http.StatusOK, map[string]any{"problem": "fileMissing", "fileName": "BAM/CRAM"})
				return
			}
			vcfPath, stepProb, stepErr := runStep([]string{"call", "all", "--input", alignment})
			if stepErr != nil {
				writeHTTPError(w, stepErr, false)
				return
			}
			if stepProb != nil {
				writeJSON(w, http.StatusOK, stepProb)
				return
			}
			currentVcf = vcfPath
		} else {
			vcf, prob, vherr := s.validateGeneLocalFile(body["vcf"], geneVCFRe, "unsupportedVcf", snap.bundleRoot)
			if vherr != nil {
				writeHTTPError(w, vherr, false)
				return
			}
			if prob != nil {
				writeJSON(w, http.StatusOK, prob)
				return
			}
			currentVcf = vcf
		}
		if currentVcf == "" {
			writeJSON(w, http.StatusOK, map[string]any{"problem": "fileMissing", "fileName": "VCF"})
			return
		}
		rawList, _ := body["annotations"].([]any)
		var chainTracks []string
		wantAcmg := false
		for _, item := range rawList {
			sItem, _ := item.(string)
			switch sItem {
			case "consequence":
				chainTracks = append(chainTracks, "vep")
			case "clinvar":
				chainTracks = append(chainTracks, "clinvar")
			case "gnomad":
				chainTracks = append(chainTracks, "gnomad")
			case "acmg":
				wantAcmg = true
			}
		}
		if len(chainTracks) > 0 {
			chainArgs := []string{"annotate", "chain", "--vcf-input", currentVcf, "--annotations", strings.Join(chainTracks, ",")}
			var scratchDir string
			if wantAcmg {
				var mkErr error
				scratchDir, mkErr = os.MkdirTemp("", "wgsextract-gene-chain-")
				if mkErr != nil {
					writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: mkErr.Error()}, false)
					return
				}
				defer func() { _ = os.RemoveAll(scratchDir) }()
				chainArgs = append(chainArgs, "--outdir", scratchDir)
			}
			nextVcf, stepProb, stepErr := runStep(chainArgs)
			if stepErr != nil {
				writeHTTPError(w, stepErr, false)
				return
			}
			if stepProb != nil {
				writeJSON(w, http.StatusOK, stepProb)
				return
			}
			if nextVcf != "" {
				currentVcf = nextVcf
			}
		}
		if wantAcmg {
			nextVcf, stepProb, stepErr := runStep([]string{"health", "acmg", "--vcf-input", currentVcf})
			if stepErr != nil {
				writeHTTPError(w, stepErr, false)
				return
			}
			if stepProb != nil {
				writeJSON(w, http.StatusOK, stepProb)
				return
			}
			if nextVcf != "" {
				currentVcf = nextVcf
			}
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "vcfPath": currentVcf})
		return

	default:
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Unsupported gene fix action.", Code: "usage"}, false)
		return
	}
}

func (s *Server) handleViewerInstall(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	resource, _ := body["resource"].(string)
	build, _ := body["build"].(string)
	build = strings.ToLower(strings.TrimSpace(build))
	// Viewer notices name builds as shown to the user.
	switch build {
	case "grch38":
		build = "hg38"
	case "grch37":
		build = "hg19"
	case "t2t-chm13":
		build = "t2t"
	}
	if build != "hg19" && build != "hg38" && (build != "t2t" || resource != "dbsnp") {
		build = ""
	}
	var args []string
	switch resource {
	case "gene-map", "transcripts":
		args = []string{"data", "get", "gene-map"}
	case "dbsnp":
		args = []string{"data", "get", "dbsnp"}
		if build != "" {
			args = append(args, "--build", build)
		}
	case "cytobands":
		args = []string{"data", "get", "cytobands"}
		if build != "" {
			args = append(args, "--build", build)
		}
	default:
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Unsupported viewer annotation resource.", Code: "usage"}, false)
		return
	}
	if herr := s.requireCurrentCLI(r.Context(), snap); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	_, cfgFile := s.loadConfiguredOutputDir(snap.manifest, snap.bundleRoot)
	extraEnv := map[string]string{}
	if cfgFile != "" {
		extraEnv["WGSEXTRACT_GUI_CONFIG_PATH"] = cfgFile
	}
	script, err := runner.ResolvePlatformScriptPath(filepath.Join(snap.bundleRoot, "scripts", "run-wgsextract.sh"), snap.bundleRoot)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: err.Error()}, false)
		return
	}
	procRes, err := s.pm.Run(r.Context(), script, args, runner.RunOptions{
		Cwd:            snap.bundleRoot,
		Env:            runner.MergeEnvironment(nil, runner.BundleEnvironment(snap.bundleRoot, s.activeWorkspaceDir(), s.cfg.AppSupportDir), s.classicCLIExtraEnv(r.Context(), extraEnv)),
		Timeout:        30 * time.Minute,
		MaxOutputBytes: 16 << 20,
		MaxErrorBytes:  64 << 10,
	})
	if err != nil {
		if r.Context().Err() != nil {
			return
		}
		writeHTTPError(w, err, false)
		return
	}
	if procRes.ExitCode == nil || *procRes.ExitCode != 0 {
		msg := strings.TrimSpace(procRes.Stderr)
		if msg == "" {
			msg = strings.TrimSpace(procRes.Stdout)
		}
		if len(msg) > 400 {
			msg = msg[len(msg)-400:]
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": false, "error": msg})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) loadGeneSymbolCatalog(snap bundleSnapshot) *geneSymbolCatalog {
	geneCatalogMu.Lock()
	defer geneCatalogMu.Unlock()
	candidates := geneCatalogCandidates(snap.bundleRoot, s.activeWorkspaceDir())
	if cachedGeneCatalog != nil && slices.Equal(candidates, cachedGeneCandidates) {
		return cachedGeneCatalog
	}
	for _, path := range candidates {
		if cat, ok := parseGeneCatalogFile(path); ok {
			cachedGeneCatalog = cat
			cachedGeneCandidates = candidates
			return cat
		}
	}
	return &geneSymbolCatalog{}
}

func geneCatalogCandidates(bundleRoot, workspaceDir string) []string {
	var out []string
	// 1. Shipped offline NCBI RefSeq gene catalog (has biotype for protein_coding priority).
	for _, pyRoot := range filepath.SplitList(os.Getenv("PYTHONPATH")) {
		if pyRoot != "" {
			out = append(out,
				filepath.Join(pyRoot, "wgsextract_cli", "assets", "panel", "genes_hg38.tsv.gz"),
				filepath.Join(pyRoot, "wgsextract_cli", "assets", "panel", "genes_hg19.tsv.gz"),
			)
		}
	}
	if appDir := strings.TrimSpace(os.Getenv("WGSEXTRACT_APP_DIR")); appDir != "" {
		out = append(out,
			filepath.Join(appDir, "src", "wgsextract_cli", "assets", "panel", "genes_hg38.tsv.gz"),
			filepath.Join(appDir, "src", "wgsextract_cli", "assets", "panel", "genes_hg19.tsv.gz"),
		)
	}
	if bundleRoot != "" {
		repoGuess := filepath.Clean(filepath.Join(bundleRoot, "..", "..", ".."))
		out = append(out,
			filepath.Join(repoGuess, "src", "wgsextract_cli", "assets", "panel", "genes_hg38.tsv.gz"),
		)
	}
	// 2. Installed reference library viewer gene tables (symbol\tchrom\tstart\tend).
	if workspaceDir != "" {
		refRoot := filepath.Join(workspaceDir, "reference")
		for _, dir := range []string{"downloads", "ref", "microarray"} {
			for _, name := range []string{"genes_hg38.tsv", "genes_hg19.tsv", "genes_t2t.tsv"} {
				out = append(out, filepath.Join(refRoot, dir, name))
			}
		}
	}
	return out
}

func parseGeneCatalogFile(path string) (*geneSymbolCatalog, bool) {
	f, err := os.Open(path)
	if err != nil {
		return nil, false
	}
	defer func() { _ = f.Close() }()

	var reader io.Reader = f
	if strings.HasSuffix(strings.ToLower(path), ".gz") {
		gz, err := gzip.NewReader(f)
		if err != nil {
			return nil, false
		}
		defer func() { _ = gz.Close() }()
		reader = gz
	}

	scanner := bufio.NewScanner(reader)
	scanner.Buffer(make([]byte, 64*1024), 1024*1024)
	symbolCol := -1
	biotypeCol := -1
	codingSet := make(map[string]struct{}, 22000)
	otherSet := make(map[string]struct{}, 40000)

	for scanner.Scan() {
		line := scanner.Text()
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		cols := strings.Split(line, "\t")
		if symbolCol < 0 {
			for i, col := range cols {
				switch col {
				case "symbol":
					symbolCol = i
				case "biotype":
					biotypeCol = i
				}
			}
			if symbolCol < 0 {
				return nil, false
			}
			continue
		}
		if symbolCol >= len(cols) {
			continue
		}
		sym := strings.ToUpper(strings.TrimSpace(cols[symbolCol]))
		if sym == "" {
			continue
		}
		isCoding := biotypeCol >= 0 && biotypeCol < len(cols) && cols[biotypeCol] == "protein_coding"
		if isCoding {
			codingSet[sym] = struct{}{}
			delete(otherSet, sym)
		} else if _, exists := codingSet[sym]; !exists {
			otherSet[sym] = struct{}{}
		}
	}
	if err := scanner.Err(); err != nil || (len(codingSet) == 0 && len(otherSet) == 0) {
		return nil, false
	}
	coding := make([]string, 0, len(codingSet))
	for sym := range codingSet {
		coding = append(coding, sym)
	}
	sort.Strings(coding)
	other := make([]string, 0, len(otherSet))
	for sym := range otherSet {
		other = append(other, sym)
	}
	sort.Strings(other)
	return &geneSymbolCatalog{coding: coding, other: other}, true
}
