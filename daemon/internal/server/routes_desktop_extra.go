package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const (
	siteBaseURL            = "https://wgse.bio/wgsextract-cli"
	cliDocsBaseURL         = siteBaseURL + "/docs"
	diagnosticDocPrefix    = cliDocsBaseURL + "/error-codes.html#"
	problemReportIssuePage = "https://github.com/WGSExtract/wgsextract-cli/issues/new"
	geneIobioConsentVer    = 2

	problemReportDraftTTL = 30 * time.Minute
	maxProblemReportDraft = 8
	maxLiveJobCards       = 200
	maxWholeCardFPBytes   = 3 << 20 // 3 MiB (matches result-card.ts)
)

var (
	diagnosticFragmentRe = regexp.MustCompile(`^[a-z][a-z0-9_]{0,99}$`)
	yfullPathRe          = regexp.MustCompile(`^/(tree|mtree)/([^/]+)/$`)
	hrasQueryRe          = regexp.MustCompile(`^dna_type=(y|mt)&hg=([^&]+)$`)
	viewerGeneSymbolRe   = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_./-]{0,63}$`)
	geneAlignmentRe      = regexp.MustCompile(`(?i)\.(bam|cram)$`)
	geneVCFRe            = regexp.MustCompile(`(?i)\.(g?vcf(\.b?gz)?|bcf)$`)
	sha256HexRe          = regexp.MustCompile(`^[a-f0-9]{64}$`)

	unknownHaplogroups = map[string]struct{}{
		"na": {}, "n/a": {}, "unknown": {}, "none": {},
		"unclassified": {}, "undetermined": {}, "-": {}, ".": {}, "..": {}, "?": {},
	}

	validGeneExports = map[string]struct{}{
		"all": {}, "rare-damaging": {}, "clinvar-plp": {}, "acmg-plp": {},
	}

	validGeneFilters = map[string]struct{}{
		"rare_damaging": {}, "clinvar_plp": {}, "acmg_plp": {},
	}

	// Exact public destinations from gui/app/shared/learn-doc-links.ts.
	allowedLearnDocURLs = map[string]struct{}{
		"https://github.com/WGSExtract/wgsextract-cli":                                                                      {},
		"https://hirisplex.erasmusmc.nl/":                                                                                   {},
		"https://github.com/marbl/CHM13":                                                                                    {},
		"https://gnomad.broadinstitute.org/":                                                                                {},
		"https://h600.org/wiki/Dante+Labs":                                                                                  {},
		"https://h600.org/wiki/Full+Genomes":                                                                                {},
		"https://h600.org/wiki/Genome+Build":                                                                                {},
		"https://h600.org/wiki/HomePage":                                                                                    {},
		"https://h600.org/wiki/Microarray+Test+Companies":                                                                   {},
		"https://h600.org/wiki/Nebula+Genomics":                                                                             {},
		"https://h600.org/wiki/Sequencing+File+Formats":                                                                     {},
		"https://h600.org/wiki/WGS+Extract":                                                                                 {},
		"https://h600.org/wiki/Waves":                                                                                       {},
		"https://isogg.org/wiki/Haplogroup":                                                                                 {},
		"https://samtools.github.io/hts-specs/CRAMv3.pdf":                                                                   {},
		"https://samtools.github.io/hts-specs/VCFv4.5.pdf":                                                                  {},
		"https://wgse.bio/wgsextract-cli/app/docs/advanced-analysis.html":                                                   {},
		"https://wgse.bio/wgsextract-cli/app/docs/genome-viewer.html":                                                       {},
		"https://wgse.bio/wgsextract-cli/app/docs/genome-viewer.html#add-panels-regions-or-coverage":                        {},
		"https://wgse.bio/wgsextract-cli/app/docs/privacy.html":                                                             {},
		"https://wgse.bio/wgsextract-cli/app/docs/reference-data.html":                                                      {},
		"https://wgse.bio/wgsextract-cli/docs/ancestry.html":                                                                {},
		"https://wgse.bio/wgsextract-cli/docs/fastq-archive.html":                                                           {},
		"https://wgse.bio/wgsextract-cli/docs/personal-report.html":                                                         {},
		"https://wgse.bio/wgsextract-cli/docs/variant-confidence.html":                                                      {},
		"https://wgse.bio/wgsextract-cli/docs/variant-confidence.html#clinvar-review-evidence-is-not-sequencing-confidence": {},
		"https://wgse.bio/wgsextract-cli/docs/variant-confidence.html#inspect-the-reads":                                    {},
		"https://wgse.bio/wgsextract-cli/docs/variant-table.html":                                                           {},
		"https://wgse.bio/wgsextract-cli/docs/variants.html":                                                                {},
		"https://wgse.bio/wgsextract-cli/docs/variants.html#one-gene":                                                       {},
		"https://wgsextract.github.io/wgsextract-cli/installation.html":                                                     {},
		"https://wiki.h600.org/STR+Extraction+from+BAM+files":                                                               {},
		"https://wiki.h600.org/WGS+Test+Companies":                                                                          {},
		"https://www.ensembl.org/info/docs/tools/vep/index.html":                                                            {},
		"https://www.h600.org/wiki/Characterizing+an+FTDNA+BigY+file":                                                       {},
		"https://www.ncbi.nlm.nih.gov/clinvar/":                                                                             {},
		"https://www.ncbi.nlm.nih.gov/grc/human":                                                                            {},
		"https://www.yfull.com/faq/":                                                                                        {},
	}
)

type problemReportDraft struct {
	URL        string
	Expires    time.Time
	BundleRoot string
}

type problemReportDraftStore struct {
	mu    sync.Mutex
	order []string
	items map[string]problemReportDraft
	now   func() time.Time
}

func newProblemReportDraftStore(nowFn func() time.Time) *problemReportDraftStore {
	if nowFn == nil {
		nowFn = time.Now
	}
	return &problemReportDraftStore{
		items: make(map[string]problemReportDraft),
		now:   nowFn,
	}
}

func (st *problemReportDraftStore) put(rawURL, bundleRoot string) string {
	id := newUUIDv4()
	st.mu.Lock()
	defer st.mu.Unlock()
	now := st.now()
	kept := st.order[:0]
	for _, k := range st.order {
		if d, ok := st.items[k]; ok && d.Expires.After(now) {
			kept = append(kept, k)
		} else {
			delete(st.items, k)
		}
	}
	st.order = kept
	for len(st.order) >= maxProblemReportDraft {
		oldest := st.order[0]
		st.order = st.order[1:]
		delete(st.items, oldest)
	}
	st.items[id] = problemReportDraft{
		URL:        rawURL,
		Expires:    now.Add(problemReportDraftTTL),
		BundleRoot: bundleRoot,
	}
	st.order = append(st.order, id)
	return id
}

func (st *problemReportDraftStore) take(id, bundleRoot string) (string, bool) {
	if id == "" {
		return "", false
	}
	st.mu.Lock()
	defer st.mu.Unlock()
	draft, ok := st.items[id]
	if !ok {
		return "", false
	}
	now := st.now()
	if !draft.Expires.After(now) || draft.BundleRoot != bundleRoot {
		return "", false
	}
	delete(st.items, id)
	for i, k := range st.order {
		if k == id {
			st.order = append(st.order[:i], st.order[i+1:]...)
			break
		}
	}
	return draft.URL, true
}

// SavedResultCard matches SavedResultCard in gui/app/shared/job-history.ts.
type SavedResultCard struct {
	Path   string `json:"path"`
	SHA256 string `json:"sha256"`
}

type liveJobCardEntry struct {
	bundleRoot string
	card       *SavedResultCard
}

type liveJobCardStore struct {
	mu    sync.Mutex
	order []string
	items map[string]*liveJobCardEntry
}

func newLiveJobCardStore() *liveJobCardStore {
	return &liveJobCardStore{
		items: make(map[string]*liveJobCardEntry),
	}
}

func (st *liveJobCardStore) Start(bundleRoot, id string) {
	if id == "" {
		return
	}
	st.mu.Lock()
	defer st.mu.Unlock()
	if _, exists := st.items[id]; !exists {
		st.order = append(st.order, id)
	}
	st.items[id] = &liveJobCardEntry{bundleRoot: bundleRoot}
	for len(st.order) > maxLiveJobCards {
		oldest := st.order[0]
		st.order = st.order[1:]
		delete(st.items, oldest)
	}
}

func (st *liveJobCardStore) Remember(bundleRoot, id string, card SavedResultCard) {
	st.mu.Lock()
	defer st.mu.Unlock()
	if entry, ok := st.items[id]; ok && entry.bundleRoot == bundleRoot {
		cp := card
		entry.card = &cp
	}
}

func (st *liveJobCardStore) Find(bundleRoot, id string) (SavedResultCard, bool) {
	st.mu.Lock()
	defer st.mu.Unlock()
	entry, ok := st.items[id]
	if !ok || entry.bundleRoot != bundleRoot || entry.card == nil {
		return SavedResultCard{}, false
	}
	return *entry.card, true
}

// requireNetworkChoice mirrors networkAllowed / requireNetworkChoice in
// gui/app/web/src/server/network-settings.ts and gui/app/shared/network-settings.ts.
func (s *Server) requireNetworkChoice(activity string) *auth.HTTPError {
	st := s.readNetworkSettingsState()
	if st.Consent == "pending" {
		return &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: "This operation is not allowed by the Network mode setting.",
			Code:    "network_disallowed",
		}
	}
	if activity == "explicit" {
		return nil
	}
	if st.EffectiveMode == "off" {
		return &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: "This operation is not allowed by the Network mode setting.",
			Code:    "network_disallowed",
		}
	}
	return nil
}

// allowedExternalDocURL mirrors diagnosticDocUrl ?? learnDocUrl ?? lineageLinkUrl
// in gui/app/web/src/server/routes/docs.ts.
func allowedExternalDocURL(href string) (string, bool) {
	if u, ok := diagnosticDocURL(href); ok {
		return u, true
	}
	if _, ok := allowedLearnDocURLs[href]; ok {
		return href, true
	}
	if u, ok := lineageLinkURL(href); ok {
		return u, true
	}
	return "", false
}

func diagnosticDocURL(href string) (string, bool) {
	if !strings.HasPrefix(href, diagnosticDocPrefix) {
		return "", false
	}
	fragment := strings.TrimPrefix(href, diagnosticDocPrefix)
	if !diagnosticFragmentRe.MatchString(fragment) {
		return "", false
	}
	return diagnosticDocPrefix + fragment, true
}

func normalizeHaplogroup(value string) (string, bool) {
	for i := 0; i < len(value); i++ {
		if value[i] <= 0x1f || value[i] == 0x7f {
			return "", false
		}
	}
	trimmed := strings.TrimSpace(value)
	if trimmed == "" || len(trimmed) > 128 {
		return "", false
	}
	if _, unk := unknownHaplogroups[strings.ToLower(trimmed)]; unk {
		return "", false
	}
	return trimmed, true
}

// encodeHaplogroup matches RFC 3986 percent-encoding (Python urllib.parse.quote(v, safe="")).
func encodeHaplogroup(value string) string {
	var b strings.Builder
	for i := 0; i < len(value); i++ {
		c := value[i]
		isUnreserved := (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
			c == '-' || c == '_' || c == '.' || c == '~'
		if isUnreserved {
			b.WriteByte(c)
		} else {
			fmt.Fprintf(&b, "%%%02X", c)
		}
	}
	return b.String()
}

func canonicalHaplogroupSegment(encoded string) (string, bool) {
	decoded, err := url.PathUnescape(encoded)
	if err != nil {
		return "", false
	}
	norm, ok := normalizeHaplogroup(decoded)
	if !ok {
		return "", false
	}
	canonical := encodeHaplogroup(norm)
	if canonical != encoded {
		return "", false
	}
	return canonical, true
}

func lineageLinkURL(href string) (string, bool) {
	parsed, err := url.Parse(href)
	if err != nil {
		return "", false
	}
	if parsed.Scheme != "https" || parsed.User != nil || parsed.Port() != "" || parsed.Fragment != "" || parsed.String() != href {
		return "", false
	}
	if parsed.Hostname() == "www.yfull.com" && parsed.RawQuery == "" && !parsed.ForceQuery {
		rawPath := parsed.EscapedPath()
		m := yfullPathRe.FindStringSubmatch(rawPath)
		if m == nil {
			return "", false
		}
		canonical, ok := canonicalHaplogroupSegment(m[2])
		if !ok {
			return "", false
		}
		out := fmt.Sprintf("https://www.yfull.com/%s/%s/", m[1], canonical)
		if out != href {
			return "", false
		}
		return out, true
	}
	if parsed.Hostname() == "hras.yseq.net" && parsed.Path == "/" {
		m := hrasQueryRe.FindStringSubmatch(parsed.RawQuery)
		if m == nil {
			return "", false
		}
		canonical, ok := canonicalHaplogroupSegment(m[2])
		if !ok {
			return "", false
		}
		out := fmt.Sprintf("https://hras.yseq.net/?dna_type=%s&hg=%s", m[1], canonical)
		if out != href {
			return "", false
		}
		return out, true
	}
	return "", false
}

// --- Docs routes (/api/next/docs/link, /api/docs/open) ---

func (s *Server) handleNextDocsLink(w http.ResponseWriter, r *http.Request, _ requestAuthInfo) {
	if herr := s.requireNetworkChoice("external"); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body struct {
		URL any `json:"url"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	rawURL, ok := body.URL.(string)
	if !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid documentation URL.", Code: "usage"}, false)
		return
	}
	resolved, ok := allowedExternalDocURL(rawURL)
	if !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid documentation URL.", Code: "usage"}, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"href": resolved})
}

func (s *Server) handleDocsOpen(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.requireNetworkChoice("external"); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body struct {
		URL any `json:"url"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	rawURL, ok := body.URL.(string)
	if !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid documentation URL.", Code: "usage"}, false)
		return
	}
	resolved, ok := allowedExternalDocURL(rawURL)
	if !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid documentation URL.", Code: "usage"}, false)
		return
	}
	if err := opener.OpenURL(r.Context(), resolved, s.openerOptions()); err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not open documentation in the system browser."}, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

// --- Certification route (/api/certification/open) ---

func (s *Server) loadCommandCertifications() map[string]string {
	s.certificationsOnce.Do(func() {
		if s.cfg.CommandCertifications != nil {
			cp := make(map[string]string, len(s.cfg.CommandCertifications))
			for k, v := range s.cfg.CommandCertifications {
				cp[k] = v
			}
			s.certificationsMap = cp
			return
		}
		if s.classicDist == nil {
			s.certificationsMap = map[string]string{}
			return
		}
		raw, err := s.classicDist.ReadFile("shared/generated/command-certifications.js", 512*1024)
		if err != nil {
			s.certificationsMap = map[string]string{}
			return
		}
		start := bytes.IndexByte(raw, '{')
		end := bytes.LastIndexByte(raw, '}')
		if start < 0 || end <= start {
			s.certificationsMap = map[string]string{}
			return
		}
		var parsed map[string]string
		if err := json.Unmarshal(raw[start:end+1], &parsed); err != nil || parsed == nil {
			s.certificationsMap = map[string]string{}
			return
		}
		s.certificationsMap = parsed
	})
	return s.certificationsMap
}

func (s *Server) handleCertificationOpen(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.requireNetworkChoice("external"); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body struct {
		Command any `json:"command"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	cmd, ok := body.Command.(string)
	if !ok || strings.TrimSpace(cmd) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a non-empty command.", Code: "usage"}, false)
		return
	}
	certs := s.loadCommandCertifications()
	if _, exists := certs[cmd]; !exists {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Unknown certification command.", Code: "not_found"}, false)
		return
	}
	slug := strings.ReplaceAll(cmd, " ", "-")
	target := fmt.Sprintf("%s/certification.html#command-%s", siteBaseURL, url.PathEscape(slug))
	if err := opener.OpenURL(r.Context(), target, s.openerOptions()); err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not open certification evidence in the system browser."}, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

// --- Gene iobio route (/api/gene/iobio/open) ---

func geneIobioBuild(build string) (string, bool) {
	switch build {
	case "hg19":
		return "GRCh37", true
	case "hg38":
		return "GRCh38", true
	default:
		return "", false
	}
}

func (s *Server) handleGeneIobioOpen(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.requireNetworkChoice("external"); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var raw map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &raw); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	ver, ok := jsonInt64Value(raw["consentVersion"])
	if !ok || ver != geneIobioConsentVer {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Opening gene.iobio requires consent for this launch.", Code: "consent_required"}, false)
		return
	}
	gene, okGene := raw["gene"].(string)
	buildRaw, okBuild := raw["build"].(string)
	build, validBuild := geneIobioBuild(buildRaw)
	if !okGene || !viewerGeneSymbolRe.MatchString(gene) || !okBuild || !validBuild {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "gene.iobio needs a gene symbol and supported reference build.", Code: "usage"}, false)
		return
	}
	// Do not record or log the selected gene in settings or errors.
	if err := s.updateAppSettingsMap(func(m map[string]any) {
		m["geneIobioConsent"] = map[string]any{
			"version":    geneIobioConsentVer,
			"acceptedAt": time.Now().UTC().Format(time.RFC3339Nano),
		}
	}); err != nil {
		writeHTTPError(w, err, false)
		return
	}
	q := url.Values{}
	q.Set("gene", gene)
	q.Set("build", build)
	target := "https://gene.iobio.io/?" + q.Encode()
	if err := opener.OpenURL(r.Context(), target, s.openerOptions()); err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not open gene.iobio in the system browser."}, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func jsonInt64Value(v any) (int64, bool) {
	switch n := v.(type) {
	case float64:
		if math.IsNaN(n) || math.IsInf(n, 0) || n != math.Trunc(n) {
			return 0, false
		}
		return int64(n), true
	case json.Number:
		i, err := n.Int64()
		return i, err == nil
	case int:
		return int64(n), true
	case int64:
		return n, true
	default:
		return 0, false
	}
}

// --- Gene page routes (/api/gene/open, /api/gene/prerequisites, /api/gene/prerequisites/install/stream) ---

type preparedGeneRequest struct {
	args        []string
	checkAction runner.ActionSpec
	requested   string
	env         map[string]string
}

func (s *Server) prepareGeneRequest(body map[string]any, snap bundleSnapshot) (*preparedGeneRequest, map[string]any, *auth.HTTPError) {
	geneRaw, _ := body["gene"].(string)
	gene := strings.TrimSpace(geneRaw)
	if !viewerGeneSymbolRe.MatchString(gene) {
		return nil, map[string]any{"problem": "invalidGene"}, nil
	}
	alignment, prob, herr := s.validateGeneLocalFile(body["alignment"], geneAlignmentRe, "unsupportedAlignment", snap.bundleRoot)
	if herr != nil || prob != nil {
		return nil, prob, herr
	}
	vcf, prob, herr := s.validateGeneLocalFile(body["vcf"], geneVCFRe, "unsupportedVcf", snap.bundleRoot)
	if herr != nil || prob != nil {
		return nil, prob, herr
	}
	var hasMinDepth bool
	var minDepthVal float64
	if rawDepth, exists := body["minDepth"]; exists && rawDepth != nil {
		f, ok := rawDepth.(float64)
		if !ok || math.IsNaN(f) || math.IsInf(f, 0) || f < 0 || f > 100000 {
			return nil, map[string]any{"problem": "invalidDepth"}, nil
		}
		hasMinDepth = true
		minDepthVal = f
	}
	requested := ""
	if rawExport, exists := body["export"]; exists && rawExport != nil {
		sExp, ok := rawExport.(string)
		if !ok {
			return nil, nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Unknown gene export.", Code: "usage"}
		}
		if _, valid := validGeneExports[sExp]; !valid {
			return nil, nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Unknown gene export.", Code: "usage"}
		}
		requested = sExp
	}
	if requested != "" && vcf == "" {
		return nil, map[string]any{"problem": "exportNeedsVcf"}, nil
	}

	_, cfgFile := s.loadConfiguredOutputDir(snap.manifest, snap.bundleRoot)
	baseArgs := []string{"info", "gene", "--gene", gene}
	if alignment != "" {
		baseArgs = append(baseArgs, "--input", alignment)
	}
	if vcf != "" {
		baseArgs = append(baseArgs, "--vcf-input", vcf)
	}
	if hasMinDepth {
		baseArgs = append(baseArgs, "--min-depth", strconv.FormatFloat(minDepthVal, 'f', -1, 64))
	}
	args := append([]string{}, baseArgs...)
	if requested != "" {
		args = append(args, "--export", requested)
	}
	args = append(args, "--json")

	extraEnv := map[string]string{}
	if cfgFile != "" {
		extraEnv["WGSEXTRACT_GUI_CONFIG_PATH"] = cfgFile
	}
	return &preparedGeneRequest{
		args: args,
		checkAction: runner.ActionSpec{
			ID:                    "gene-page",
			Title:                 "Gene page",
			PrerequisiteArguments: baseArgs,
		},
		requested: requested,
		env:       extraEnv,
	}, nil, nil
}

func (s *Server) validateGeneLocalFile(raw any, pattern *regexp.Regexp, unsupportedProblem, bundleRoot string) (string, map[string]any, *auth.HTTPError) {
	if raw == nil || raw == "" {
		return "", nil, nil
	}
	str, ok := raw.(string)
	if !ok || len(str) > 4096 {
		return "", nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Gene page inputs must be local file paths.", Code: "usage"}
	}
	expanded := expandWorkspaceTokens(strings.TrimSpace(str), bundleRoot, s.activeWorkspaceDir())
	fileName := filepath.Base(expanded)
	if !filepath.IsAbs(expanded) {
		return "", map[string]any{"problem": "pathNotAbsolute", "fileName": fileName}, nil
	}
	if !pattern.MatchString(expanded) {
		return "", map[string]any{"problem": unsupportedProblem, "fileName": fileName}, nil
	}
	st, err := os.Stat(expanded)
	if err != nil {
		if os.IsNotExist(err) || errors.Is(err, os.ErrNotExist) {
			return "", map[string]any{"problem": "fileMissing", "fileName": fileName}, nil
		}
		return "", nil, &auth.HTTPError{Status: http.StatusInternalServerError, Message: err.Error()}
	}
	if !st.Mode().IsRegular() {
		return "", map[string]any{"problem": "fileMissing", "fileName": fileName}, nil
	}
	return expanded, nil, nil
}

func expandWorkspaceTokens(value, bundleRoot, usersWorkspace string) string {
	ws := usersWorkspace
	if ws == "" {
		ws = bundleRoot
	}
	out := value
	if strings.HasPrefix(out, "{{usersWorkspace}}") && (len(out) == len("{{usersWorkspace}}") || out[len("{{usersWorkspace}}")] == '/' || out[len("{{usersWorkspace}}")] == '\\') {
		out = ws + out[len("{{usersWorkspace}}"):]
	} else if strings.HasPrefix(out, "{{bundleWorkspace}}") && (len(out) == len("{{bundleWorkspace}}") || out[len("{{bundleWorkspace}}")] == '/' || out[len("{{bundleWorkspace}}")] == '\\') {
		out = bundleRoot + out[len("{{bundleWorkspace}}"):]
	} else if strings.HasPrefix(out, "{{bundleRoot}}") && (len(out) == len("{{bundleRoot}}") || out[len("{{bundleRoot}}")] == '/' || out[len("{{bundleRoot}}")] == '\\') {
		out = bundleRoot + out[len("{{bundleRoot}}"):]
	}
	return runner.ResolveUserPath(out, bundleRoot)
}

func (s *Server) handleGeneOpen(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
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
	prepared, prob, herr := s.prepareGeneRequest(body, snap)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if prob != nil {
		writeJSON(w, http.StatusOK, prob)
		return
	}
	script, err := runner.ResolvePlatformScriptPath(filepath.Join(snap.bundleRoot, "scripts", "run-wgsextract.sh"), snap.bundleRoot)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: err.Error()}, false)
		return
	}
	procRes, err := s.pm.Run(r.Context(), script, prepared.args, runner.RunOptions{
		Cwd:            snap.bundleRoot,
		Env:            runner.MergeEnvironment(nil, runner.BundleEnvironment(snap.bundleRoot, s.activeWorkspaceDir(), s.cfg.AppSupportDir), s.classicCLIExtraEnv(r.Context(), prepared.env)),
		Timeout:        300 * time.Second,
		MaxOutputBytes: 64 << 20,
		MaxErrorBytes:  64 << 10,
	})
	if err != nil {
		if r.Context().Err() != nil {
			return
		}
		writeHTTPError(w, err, false)
		return
	}
	var doc *runner.ResultDocument
	if !procRes.StdoutTruncated {
		doc = runner.ParseResultDocumentText(procRes.Stdout, "wgsextract.result/1")
	}
	if doc == nil || doc.Status != "ok" {
		problem, message := classifyGeneFailure(doc, procRes.ExitCode, procRes.Stderr)
		writeJSON(w, http.StatusOK, map[string]any{"problem": problem, "message": message})
		return
	}
	page, err := parseGeneDocument(doc.Raw["details"])
	if err != nil {
		writeJSON(w, http.StatusOK, map[string]any{"problem": "geneFailed", "message": err.Error()})
		return
	}
	if prepared.requested == "" {
		writeJSON(w, http.StatusOK, map[string]any{"document": page})
		return
	}
	s.RememberResultPaths(snap.bundleRoot, doc.Paths()...)
	resp := map[string]any{"document": page}
	for _, out := range doc.Outputs {
		if out.Role == "variant_table" {
			resp["exportPath"] = out.Path
			rows := 0.0
			if rawRows, ok := out.Metrics["rows"]; ok {
				switch v := rawRows.(type) {
				case float64:
					rows = v
				case int:
					rows = float64(v)
				}
			}
			resp["exportRows"] = rows
			break
		}
	}
	writeJSON(w, http.StatusOK, resp)
}

func classifyGeneFailure(doc *runner.ResultDocument, exitCode *int, stderr string) (problem, message string) {
	if doc != nil && doc.Error != nil {
		code := doc.Error.Code
		msg := doc.Error.Message
		if code == "usage" || code == "invalid_argument" || (exitCode != nil && *exitCode == 2) {
			return "geneUsage", msg
		}
		if code == "missing_tool" || code == "tool_not_found" || code == "missing_reference" {
			return "geneToolMissing", msg
		}
		if msg != "" {
			return "geneFailed", msg
		}
	}
	trimmed := strings.TrimSpace(stderr)
	lastLine := ""
	if trimmed != "" {
		lines := strings.Split(strings.ReplaceAll(trimmed, "\r\n", "\n"), "\n")
		lastLine = lines[len(lines)-1]
	}
	if exitCode != nil && *exitCode == 2 {
		return "geneUsage", lastLine
	}
	return "geneFailed", lastLine
}

// parseGeneDocument transforms a CLI wgsextract.gene/1 details object into the GUI GeneDocument
// schema, matching geneDocument() in gui/app/shared/gene-page.ts.
func parseGeneDocument(value any) (map[string]any, error) {
	doc, ok := value.(map[string]any)
	if !ok {
		return nil, errors.New("Gene document is not an object.")
	}
	if doc["schema"] != "wgsextract.gene/1" {
		return nil, errors.New("Not a wgsextract.gene/1 document.")
	}
	reqMap := func(v any, what string) (map[string]any, error) {
		m, ok := v.(map[string]any)
		if !ok {
			return nil, fmt.Errorf("%s is not an object.", what)
		}
		return m, nil
	}
	reqList := func(v any, what string) ([]any, error) {
		a, ok := v.([]any)
		if !ok {
			return nil, fmt.Errorf("%s is not a list.", what)
		}
		return a, nil
	}
	reqStr := func(v any, what string) (string, error) {
		s, ok := v.(string)
		if !ok {
			return "", fmt.Errorf("%s is not text.", what)
		}
		return s, nil
	}
	optStr := func(v any) string {
		s, _ := v.(string)
		return s
	}
	reqNum := func(v any, what string) (float64, error) {
		f, ok := v.(float64)
		if !ok || math.IsNaN(f) || math.IsInf(f, 0) {
			return 0, fmt.Errorf("%s is not a number.", what)
		}
		return f, nil
	}
	optNum := func(v any, what string) (any, error) {
		if v == nil {
			return nil, nil
		}
		return reqNum(v, what)
	}
	parseStats := func(v any, what string) (map[string]any, error) {
		m, err := reqMap(v, what)
		if err != nil {
			return nil, err
		}
		mean, err := reqNum(m["mean"], what)
		if err != nil {
			return nil, err
		}
		minVal, err := reqNum(m["min"], what)
		if err != nil {
			return nil, err
		}
		cf, err := reqNum(m["callable_fraction"], what)
		if err != nil {
			return nil, err
		}
		return map[string]any{"mean": mean, "min": minVal, "callableFraction": cf}, nil
	}

	build, err := reqStr(doc["build"], "build")
	if err != nil {
		return nil, err
	}
	geneMap, err := reqMap(doc["gene"], "gene")
	if err != nil {
		return nil, err
	}
	symbol, err := reqStr(geneMap["symbol"], "gene symbol")
	if err != nil {
		return nil, err
	}
	chrom, err := reqStr(geneMap["chrom"], "gene contig")
	if err != nil {
		return nil, err
	}
	gStart, err := reqNum(geneMap["start"], "gene start")
	if err != nil {
		return nil, err
	}
	gEnd, err := reqNum(geneMap["end"], "gene end")
	if err != nil {
		return nil, err
	}
	locus, err := reqStr(geneMap["locus"], "gene locus")
	if err != nil {
		return nil, err
	}

	txMap, err := reqMap(doc["transcripts"], "transcripts")
	if err != nil {
		return nil, err
	}
	txRawItems, err := reqList(txMap["items"], "transcripts")
	if err != nil {
		return nil, err
	}
	txItems := make([]any, 0, len(txRawItems))
	for _, rawTx := range txRawItems {
		item, err := reqMap(rawTx, "transcript")
		if err != nil {
			return nil, err
		}
		acc, err := reqStr(item["accession"], "accession")
		if err != nil {
			return nil, err
		}
		strand, err := reqStr(item["strand"], "strand")
		if err != nil {
			return nil, err
		}
		start, err := reqNum(item["start"], "transcript start")
		if err != nil {
			return nil, err
		}
		end, err := reqNum(item["end"], "transcript end")
		if err != nil {
			return nil, err
		}
		cdsStart, err := optNum(item["cds_start"], "CDS start")
		if err != nil {
			return nil, err
		}
		cdsEnd, err := optNum(item["cds_end"], "CDS end")
		if err != nil {
			return nil, err
		}
		rawExons, err := reqList(item["exons"], "exons")
		if err != nil {
			return nil, err
		}
		exons := make([][]float64, 0, len(rawExons))
		for _, re := range rawExons {
			pair, err := reqList(re, "exon")
			if err != nil || len(pair) < 2 {
				return nil, errors.New("exon is not a number.")
			}
			es, err := reqNum(pair[0], "exon")
			if err != nil {
				return nil, err
			}
			ee, err := reqNum(pair[1], "exon")
			if err != nil {
				return nil, err
			}
			exons = append(exons, []float64{es, ee})
		}
		txItems = append(txItems, map[string]any{
			"accession": acc,
			"strand":    strand,
			"start":     start,
			"end":       end,
			"cdsStart":  cdsStart,
			"cdsEnd":    cdsEnd,
			"exons":     exons,
		})
	}

	varMap, err := reqMap(doc["variants"], "variants")
	if err != nil {
		return nil, err
	}
	variantsOk := varMap["status"] == "ok"
	varStatus := "missing"
	annotations := []string{}
	provenance := []any{}
	rareAF := 0.0
	varRows := []any{}
	varTotal := 0.0
	if variantsOk {
		varStatus = "ok"
		rawAnn, err := reqList(varMap["annotations"], "annotations")
		if err != nil {
			return nil, err
		}
		for _, ra := range rawAnn {
			s, err := reqStr(ra, "annotation")
			if err != nil {
				return nil, err
			}
			annotations = append(annotations, s)
		}
		rawProv, err := reqList(varMap["provenance"], "provenance")
		if err != nil {
			return nil, err
		}
		for _, rp := range rawProv {
			pm, err := reqMap(rp, "provenance")
			if err != nil {
				return nil, err
			}
			an, err := reqStr(pm["annotation"], "annotation")
			if err != nil {
				return nil, err
			}
			rawHdr, err := reqList(pm["header"], "header")
			if err != nil {
				return nil, err
			}
			hdr := make([]string, 0, len(rawHdr))
			for _, h := range rawHdr {
				hs, err := reqStr(h, "header line")
				if err != nil {
					return nil, err
				}
				hdr = append(hdr, hs)
			}
			provenance = append(provenance, map[string]any{"annotation": an, "header": hdr})
		}
		rareAF, err = reqNum(varMap["rare_af"], "rare AF")
		if err != nil {
			return nil, err
		}
		rawRows, err := reqList(varMap["rows"], "variant rows")
		if err != nil {
			return nil, err
		}
		for _, rr := range rawRows {
			rm, err := reqMap(rr, "variant row")
			if err != nil {
				return nil, err
			}
			rawF, err := reqList(rm["filters"], "filters")
			if err != nil {
				return nil, err
			}
			filters := []string{}
			for _, rf := range rawF {
				if fs, ok := rf.(string); ok {
					if _, valid := validGeneFilters[fs]; valid {
						filters = append(filters, fs)
					}
				}
			}
			vals := make(map[string]any, len(rm))
			for k, v := range rm {
				if k == "filters" {
					continue
				}
				switch tv := v.(type) {
				case string:
					vals[k] = tv
				case float64:
					if !math.IsNaN(tv) && !math.IsInf(tv, 0) {
						vals[k] = tv
					} else {
						vals[k] = nil
					}
				default:
					vals[k] = nil
				}
			}
			varRows = append(varRows, map[string]any{"values": vals, "filters": filters})
		}
		varTotal, err = reqNum(varMap["total"], "variant total")
		if err != nil {
			return nil, err
		}
	}

	covMap, err := reqMap(doc["coverage"], "coverage")
	if err != nil {
		return nil, err
	}
	covOk := covMap["status"] == "ok"
	covStatus := "missing"
	covThreshold := 0.0
	var covGene any
	covBins := []any{}
	covExons := []any{}
	if covOk {
		covStatus = "ok"
		covThreshold, err = reqNum(covMap["threshold"], "threshold")
		if err != nil {
			return nil, err
		}
		covGene, err = parseStats(covMap["gene"], "gene coverage")
		if err != nil {
			return nil, err
		}
		rawBins, err := reqList(covMap["bins"], "bins")
		if err != nil {
			return nil, err
		}
		for _, rb := range rawBins {
			bm, err := reqMap(rb, "bin")
			if err != nil {
				return nil, err
			}
			bs, err := reqNum(bm["start"], "bin start")
			if err != nil {
				return nil, err
			}
			be, err := reqNum(bm["end"], "bin end")
			if err != nil {
				return nil, err
			}
			st, err := parseStats(bm, "bin")
			if err != nil {
				return nil, err
			}
			st["start"] = bs
			st["end"] = be
			covBins = append(covBins, st)
		}
		rawExons, err := reqList(covMap["exons"], "exon coverage")
		if err != nil {
			return nil, err
		}
		for _, re := range rawExons {
			em, err := reqMap(re, "exon coverage")
			if err != nil {
				return nil, err
			}
			es, err := reqNum(em["start"], "exon start")
			if err != nil {
				return nil, err
			}
			ee, err := reqNum(em["end"], "exon end")
			if err != nil {
				return nil, err
			}
			st, err := parseStats(em, "exon")
			if err != nil {
				return nil, err
			}
			st["start"] = es
			st["end"] = ee
			st["below"] = em["below"] == true
			covExons = append(covExons, st)
		}
	}

	rawNotices, err := reqList(doc["notices"], "notices")
	if err != nil {
		return nil, err
	}
	notices := make([]any, 0, len(rawNotices))
	for _, rn := range rawNotices {
		nm, err := reqMap(rn, "notice")
		if err != nil {
			return nil, err
		}
		code, err := reqStr(nm["code"], "notice code")
		if err != nil {
			return nil, err
		}
		notices = append(notices, map[string]any{
			"code":       code,
			"message":    optStr(nm["message"]),
			"command":    optStr(nm["command"]),
			"annotation": optStr(nm["annotation"]),
		})
	}

	return map[string]any{
		"build": build,
		"gene": map[string]any{
			"symbol": symbol,
			"chrom":  chrom,
			"start":  gStart,
			"end":    gEnd,
			"locus":  locus,
			"source": optStr(geneMap["source"]),
		},
		"transcripts": map[string]any{
			"source": optStr(txMap["source"]),
			"items":  txItems,
		},
		"variants": map[string]any{
			"status":         varStatus,
			"file":           optStr(varMap["file"]),
			"annotations":    annotations,
			"provenance":     provenance,
			"rareAF":         rareAF,
			"acmgDisclaimer": optStr(varMap["acmg_disclaimer"]),
			"rows":           varRows,
			"total":          varTotal,
			"truncated":      varMap["truncated"] == true,
		},
		"coverage": map[string]any{
			"status":    covStatus,
			"threshold": covThreshold,
			"gene":      covGene,
			"bins":      covBins,
			"exons":     covExons,
		},
		"notices": notices,
	}, nil
}

func (s *Server) handleGenePrerequisites(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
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
	prepared, prob, herr := s.prepareGeneRequest(body, snap)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if prob != nil {
		writeJSON(w, http.StatusOK, prob)
		return
	}
	missing := runner.MissingPrerequisites(r.Context(), snap.manifest, prepared.checkAction, runner.CommandContext{}, snap.bundleRoot, s.pm, runner.PrerequisiteOptions{
		UsersWorkspace:   s.activeWorkspaceDir(),
		AppDataDir:       s.cfg.AppSupportDir,
		ExtraEnv:         s.classicCLIExtraEnv(r.Context(), prepared.env),
		IsOnlineOnlyPath: s.cfg.IsOnlineOnlyPath,
	})
	writeJSON(w, http.StatusOK, map[string]any{"missing": missing})
}

func (s *Server) handleGenePrerequisitesInstallStream(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.requireNetworkChoice("explicit"); herr != nil {
		writeHTTPError(w, herr, false)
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
	id, ok := body["id"].(string)
	if !ok || strings.TrimSpace(id) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a non-empty prerequisite id.", Code: "usage"}, false)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	prepared, prob, herr := s.prepareGeneRequest(body, snap)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if prob != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid gene page inputs.", Code: "usage"}, false)
		return
	}
	s.streamPrerequisiteInstall(w, r, snap, prepared.checkAction, id, runner.CommandContext{}, prepared.env)
}

// --- Classic prerequisites routes (/api/prerequisites, /api/prerequisites/install/stream) ---

func (s *Server) handlePrerequisites(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body struct {
		Action  *runner.ActionReference `json:"action"`
		Context any                     `json:"context"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Action == nil || body.Action.PageID == "" || body.Action.SectionID == "" || body.Action.ActionID == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid action reference.", Code: "usage"}, false)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	action, err := runner.ResolveActionReference(snap.manifest, *body.Action, snap.dynamicActions)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: err.Error(), Code: "not_found"}, false)
		return
	}
	cmdCtx := s.parseCommandContextFromBody(body.Context, snap.manifest, snap.bundleRoot)
	missing := runner.MissingPrerequisites(r.Context(), snap.manifest, action, cmdCtx, snap.bundleRoot, s.pm, runner.PrerequisiteOptions{
		UsersWorkspace:   s.activeWorkspaceDir(),
		AppDataDir:       s.cfg.AppSupportDir,
		ExtraEnv:         s.classicCLIExtraEnv(r.Context(), nil),
		IsOnlineOnlyPath: s.cfg.IsOnlineOnlyPath,
	})
	writeJSON(w, http.StatusOK, map[string]any{"missing": missing})
}

func (s *Server) handlePrerequisitesInstallStream(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.requireNetworkChoice("explicit"); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body struct {
		Action  *runner.ActionReference `json:"action"`
		ID      string                  `json:"id"`
		Context any                     `json:"context"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Action == nil || body.Action.PageID == "" || body.Action.SectionID == "" || body.Action.ActionID == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid action reference.", Code: "usage"}, false)
		return
	}
	if strings.TrimSpace(body.ID) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a non-empty prerequisite id.", Code: "usage"}, false)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	action, err := runner.ResolveActionReference(snap.manifest, *body.Action, snap.dynamicActions)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: err.Error(), Code: "not_found"}, false)
		return
	}
	cmdCtx := s.parseCommandContextFromBody(body.Context, snap.manifest, snap.bundleRoot)
	s.streamPrerequisiteInstall(w, r, snap, action, body.ID, cmdCtx, nil)
}

func (s *Server) streamPrerequisiteInstall(
	w http.ResponseWriter,
	r *http.Request,
	snap bundleSnapshot,
	action runner.ActionSpec,
	id string,
	cmdCtx runner.CommandContext,
	extraEnv map[string]string,
) {
	sw := newEventStreamWriterWithTimeout(w, r, s.cfg.StreamWriteTimeout)
	sw.Start()
	unbind := sw.BindCancel(r.Context())
	defer func() {
		s.invalidateToolsCache()
		s.invalidateReferencesCache()
		unbind()
		sw.Close()
	}()

	_, err := runner.InstallPrerequisite(r.Context(), snap.manifest, action, id, cmdCtx, snap.bundleRoot, s.pm, func(ev runner.ActionEvent) {
		if ev.Type == "complete" && ev.Result != nil && ev.Result.ResultDocument != nil {
			s.RememberResultPaths(snap.bundleRoot, ev.Result.ResultDocument.Paths()...)
		}
		if ev.Type == "complete" {
			_ = sw.EmitTerminal(ev)
			return
		}
		_ = sw.Emit(ev)
	}, runner.PrerequisiteOptions{
		UsersWorkspace:   s.activeWorkspaceDir(),
		AppDataDir:       s.cfg.AppSupportDir,
		ExtraEnv:         s.classicCLIExtraEnv(r.Context(), extraEnv),
		IsOnlineOnlyPath: s.cfg.IsOnlineOnlyPath,
	})
	if err != nil {
		_ = sw.EmitTerminal(map[string]any{"type": "error", "error": err.Error()})
	}
}

// --- Next problem report routes (/api/next/problem-report/preview, /api/next/problem-report/open) ---

func problemReportTextOption(body map[string]any, key string, maxLen int) ([]string, *auth.HTTPError) {
	raw, exists := body[key]
	if !exists || raw == nil {
		return nil, nil
	}
	s, ok := raw.(string)
	if !ok {
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: fmt.Sprintf("Invalid %s.", key), Code: "usage"}
	}
	trimmed := strings.TrimSpace(s)
	if trimmed == "" {
		return nil, nil
	}
	if len(trimmed) > maxLen || strings.ContainsRune(trimmed, 0) {
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: fmt.Sprintf("Invalid %s.", key), Code: "usage"}
	}
	return []string{fmt.Sprintf("--%s=%s", key, trimmed)}, nil
}

func problemReportNumericOption(body map[string]any, key string, minVal, maxVal int64) ([]string, *auth.HTTPError) {
	raw, exists := body[key]
	if !exists {
		return nil, nil
	}
	n, ok := jsonInt64Value(raw)
	if !ok || n < minVal || n > maxVal {
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: fmt.Sprintf("Invalid %s.", key), Code: "usage"}
	}
	return []string{fmt.Sprintf("--%s=%d", key, n)}, nil
}

func (s *Server) handleNextProblemReportPreview(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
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
	if snap.manifest == nil || snap.manifest.ID != "wgs-extract" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found", Code: "not_found"}, false)
		return
	}
	var lastFailed bool
	if lf, exists := body["lastFailed"]; exists {
		b, ok := lf.(bool)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid report source.", Code: "usage"}, false)
			return
		}
		lastFailed = b
	}

	args := []string{"report-issue", "--json", "--print"}
	if lastFailed {
		args = append(args, "--last-failed")
	}
	for _, spec := range []struct {
		key string
		max int
	}{{"title", 250}, {"description", 5000}} {
		opt, herr := problemReportTextOption(body, spec.key, spec.max)
		if herr != nil {
			writeHTTPError(w, herr, false)
			return
		}
		args = append(args, opt...)
	}
	for _, spec := range []struct {
		key      string
		min, max int64
	}{{"log-lines", 0, 500}, {"max-url-length", 1000, 8000}} {
		opt, herr := problemReportNumericOption(body, spec.key, spec.min, spec.max)
		if herr != nil {
			writeHTTPError(w, herr, false)
			return
		}
		args = append(args, opt...)
	}

	script, err := runner.ResolvePlatformScriptPath(filepath.Join(snap.bundleRoot, "scripts", "run-wgsextract.sh"), snap.bundleRoot)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "localDiagnosticUnavailable", Code: "diagnostic_unavailable"}, false)
		return
	}
	procRes, err := s.pm.Run(r.Context(), script, args, runner.RunOptions{
		Cwd:            snap.bundleRoot,
		Env:            runner.MergeEnvironment(nil, runner.BundleEnvironment(snap.bundleRoot, s.activeWorkspaceDir(), s.cfg.AppSupportDir), s.classicCLIExtraEnv(r.Context(), nil)),
		Timeout:        30 * time.Second,
		MaxOutputBytes: 512 * 1024,
	})
	if err != nil || procRes.ExitCode == nil || *procRes.ExitCode != 0 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "localDiagnosticUnavailable", Code: "diagnostic_unavailable"}, false)
		return
	}
	var result map[string]any
	if err := json.Unmarshal([]byte(procRes.Stdout), &result); err != nil || result == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "localDiagnosticUnavailable", Code: "diagnostic_unavailable"}, false)
		return
	}
	details, ok := result["details"].(map[string]any)
	if !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "localDiagnosticUnavailable", Code: "diagnostic_unavailable"}, false)
		return
	}
	rawURL, _ := details["url"].(string)
	parsed, err := url.Parse(rawURL)
	if err != nil ||
		parsed.Scheme+"://"+parsed.Host+parsed.Path != problemReportIssuePage ||
		parsed.User != nil ||
		parsed.Fragment != "" ||
		parsed.Query().Get("template") != "bug_report.yml" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "localDiagnosticUnavailable", Code: "diagnostic_unavailable"}, false)
		return
	}
	q := parsed.Query()
	title := q.Get("title")
	diagnostics := q.Get("diagnostics")
	if title == "" || diagnostics == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "localDiagnosticUnavailable", Code: "diagnostic_unavailable"}, false)
		return
	}
	var description any
	descStr := ""
	if q.Has("what-happened") {
		descStr = q.Get("what-happened")
		description = descStr
	}
	detailDiag, _ := details["diagnostics"].(string)
	detailTitle, _ := details["title"].(string)
	detailDesc, _ := details["description"].(string)
	shortened := diagnostics != detailDiag || title != detailTitle || descStr != detailDesc

	id := s.problemReportDrafts.put(parsed.String(), snap.bundleRoot)
	writeJSON(w, http.StatusOK, map[string]any{
		"id":          id,
		"title":       title,
		"diagnostics": diagnostics,
		"description": description,
		"shortened":   shortened,
	})
}

func (s *Server) handleNextProblemReportOpen(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.requireNetworkChoice("external"); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body struct {
		Confirmed any `json:"confirmed"`
		ID        any `json:"id"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Confirmed != true {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Report consent required.", Code: "consent_required"}, false)
		return
	}
	id, ok := body.ID.(string)
	if !ok || strings.TrimSpace(id) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a non-empty id.", Code: "usage"}, false)
		return
	}
	draftURL, ok := s.problemReportDrafts.take(id, s.activeBundleRoot())
	if !ok {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "Report preview expired.", Code: "expired"}, false)
		return
	}
	if err := opener.OpenURL(r.Context(), draftURL, s.openerOptions()); err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not open problem report in the system browser."}, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

// --- Classic Job History Result Card (/api/jobs/result-card) ---

func (s *Server) computeSavedResultCard(ctx context.Context, doc *runner.ResultDocument, bundleRoot string) *SavedResultCard {
	if doc == nil {
		return nil
	}
	var cardFile *runner.ResultFile
	for i := range doc.Outputs {
		if doc.Outputs[i].Role == "result_card" && strings.HasSuffix(doc.Outputs[i].Path, resultCardSuffix) {
			cardFile = &doc.Outputs[i]
			break
		}
	}
	if cardFile == nil {
		return nil
	}
	fp := ""
	if rawOutputs, ok := doc.Raw["outputs"].([]any); ok {
		for _, ro := range rawOutputs {
			om, ok := ro.(map[string]any)
			if !ok {
				continue
			}
			if p, _ := om["path"].(string); p == cardFile.Path {
				fp, _ = om["fingerprint"].(string)
				break
			}
		}
	}
	if !strings.HasPrefix(fp, "wgse-fp1:") {
		return nil
	}
	resolved := cardFile.Path
	if !filepath.IsAbs(resolved) {
		resolved = filepath.Join(bundleRoot, resolved)
	}
	absPath, err := filepath.Abs(resolved)
	if err != nil || !strings.HasSuffix(absPath, resultCardSuffix) {
		return nil
	}
	contents, err := s.readCardBytes(ctx, absPath)
	if err != nil || len(contents) > maxWholeCardFPBytes {
		return nil
	}
	hFP := sha256.New()
	fmt.Fprintf(hFP, "wgse-fp1\x00%d\x00", len(contents))
	hFP.Write(contents)
	if fp != "wgse-fp1:"+hex.EncodeToString(hFP.Sum(nil)) {
		return nil
	}
	sum := sha256.Sum256(contents)
	return &SavedResultCard{
		Path:   absPath,
		SHA256: hex.EncodeToString(sum[:]),
	}
}

func (s *Server) readCardBytes(ctx context.Context, absPath string) ([]byte, error) {
	if opener.ValidatePathForOS(absPath, runtime.GOOS) != nil {
		return nil, os.ErrNotExist
	}
	if canonical, cerr := filepath.EvalSymlinks(absPath); cerr == nil && !strings.HasSuffix(canonical, resultCardSuffix) {
		return nil, os.ErrNotExist
	}
	isOnlineOnly := s.cfg.IsOnlineOnlyPath
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	if online, oerr := isOnlineOnly(ctx, absPath); oerr != nil || online {
		return nil, &auth.HTTPError{Status: http.StatusConflict, Message: "Result card is stored online-only and has not been downloaded locally.", Code: "online_only"}
	}
	var data []byte
	readErr := dataless.WithoutMaterialization(func() error {
		f, st, oerr := confined.OpenRegularReadOnlyNonBlocking(absPath)
		if oerr != nil {
			return oerr
		}
		defer f.Close()
		if st.Size() > maxResultCardBytes {
			return confined.ErrTooLarge
		}
		b, rerr := io.ReadAll(io.LimitReader(f, maxResultCardBytes+1))
		if rerr != nil {
			return rerr
		}
		if int64(len(b)) > maxResultCardBytes {
			return confined.ErrTooLarge
		}
		data = b
		return nil
	})
	return data, readErr
}

func (s *Server) handleJobsResultCard(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body struct {
		ID any `json:"id"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	id, ok := body.ID.(string)
	if !ok || strings.TrimSpace(id) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a non-empty job id.", Code: "usage"}, false)
		return
	}
	bundleRoot := s.activeBundleRoot()
	var card *SavedResultCard

	// Check on-disk state.json first (workspace moves update on-disk paths).
	state := s.readBundleState(bundleRoot)
	if rawHist, ok := state["jobHistory"].([]any); ok {
		for _, rawJob := range rawHist {
			jm, ok := rawJob.(map[string]any)
			if !ok || jm["id"] != id {
				continue
			}
			if rc, ok := jm["resultCard"].(map[string]any); ok {
				p, _ := rc["path"].(string)
				d, _ := rc["sha256"].(string)
				if filepath.IsAbs(p) && sha256HexRe.MatchString(d) {
					card = &SavedResultCard{Path: p, SHA256: d}
				}
			}
			break
		}
	}
	if card == nil {
		if live, found := s.liveJobCards.Find(bundleRoot, id); found {
			card = &live
		}
	}
	if card == nil || !strings.HasSuffix(card.Path, resultCardSuffix) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Saved result card is unavailable.", Code: "not_found"}, false)
		return
	}
	data, err := s.readCardBytes(r.Context(), card.Path)
	if err != nil {
		var herr *auth.HTTPError
		if errors.As(err, &herr) {
			writeHTTPError(w, herr, false)
			return
		}
		if errors.Is(err, confined.ErrTooLarge) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Message: "Result card exceeds maximum size.", Code: "too_large"}, false)
			return
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Saved result card is unavailable.", Code: "not_found"}, false)
		return
	}
	sum := sha256.Sum256(data)
	if hex.EncodeToString(sum[:]) != card.SHA256 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Saved result card is unavailable.", Code: "not_found"}, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"path": card.Path,
		"name": filepath.Base(card.Path),
		"html": string(data),
	})
}
