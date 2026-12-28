package viewer

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

func minimalBGZF(t *testing.T, text string) []byte {
	t.Helper()
	var gzBuf bytes.Buffer
	zw := gzip.NewWriter(&gzBuf)
	if _, err := zw.Write([]byte(text)); err != nil {
		t.Fatalf("gzip write: %v", err)
	}
	if err := zw.Close(); err != nil {
		t.Fatalf("gzip close: %v", err)
	}
	gz := gzBuf.Bytes()
	// Insert BGZF BC subfield (XLEN=6, SI1='B', SI2='C', SLEN=2, BSIZE=blockLen-1) and set FLG|=FEXTRA(4).
	extra := []byte{6, 0, 'B', 'C', 2, 0, 0, 0}
	block := make([]byte, 0, len(gz)+len(extra))
	block = append(block, gz[0], gz[1], gz[2], gz[3]|4)
	block = append(block, gz[4:10]...)
	block = append(block, extra...)
	block = append(block, gz[10:]...)
	binary.LittleEndian.PutUint16(block[16:18], uint16(len(block)-1))
	return block
}

func minimalTabix(t *testing.T, contigs []string, preset TabixPreset) []byte {
	t.Helper()
	names := []byte(strings.Join(contigs, "\x00") + "\x00")
	header := make([]byte, 36)
	copy(header[0:4], "TBI\x01")
	binary.LittleEndian.PutUint32(header[4:8], uint32(len(contigs)))
	var fmtCode, colEnd uint32
	switch preset {
	case TabixPresetVCF:
		fmtCode = 2
		colEnd = 0
	case TabixPresetRsidTab:
		fmtCode = 0
		colEnd = 2
	default:
		fmtCode = 65536
		colEnd = 3
	}
	binary.LittleEndian.PutUint32(header[8:12], fmtCode)
	binary.LittleEndian.PutUint32(header[12:16], 1)
	binary.LittleEndian.PutUint32(header[16:20], 2)
	binary.LittleEndian.PutUint32(header[20:24], colEnd)
	binary.LittleEndian.PutUint32(header[24:28], uint32('#'))
	binary.LittleEndian.PutUint32(header[28:32], 0)
	binary.LittleEndian.PutUint32(header[32:36], uint32(len(names)))
	body := make([]byte, len(contigs)*8)
	raw := append(append(header, names...), body...)

	var gzBuf bytes.Buffer
	zw := gzip.NewWriter(&gzBuf)
	if _, err := zw.Write(raw); err != nil {
		t.Fatalf("tabix gzip write: %v", err)
	}
	if err := zw.Close(); err != nil {
		t.Fatalf("tabix gzip close: %v", err)
	}
	return gzBuf.Bytes()
}

func cytobandTableForBuild(build string) string {
	lengths := CytobandChromosomeLengths(build)
	var b strings.Builder
	chr1Len := lengths["chr1"]
	fmt.Fprintf(&b, "chr1\t0\t100\tp36.33\tgneg\nchr1\t100\t%d\tq44\tgpos100\n", chr1Len)
	for i := 2; i <= 22; i++ {
		chr := fmt.Sprintf("chr%d", i)
		fmt.Fprintf(&b, "%s\t0\t%d\tp11\tgneg\n", chr, lengths[chr])
	}
	fmt.Fprintf(&b, "chrX\t0\t%d\tp11\tgneg\n", lengths["chrX"])
	fmt.Fprintf(&b, "chrY\t0\t%d\tq11.221\tgneg\n", lengths["chrY"])
	return b.String()
}

func buildTestRsidSQLite(t *testing.T, dbPath, build string, rows [][3]string, withoutRowIDMeta bool) {
	t.Helper()
	python, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python3/python unavailable to build SQLite fixture")
	}
	rowsJSON, err := json.Marshal(rows)
	if err != nil {
		t.Fatalf("marshal rows: %v", err)
	}
	withoutClause := ""
	if withoutRowIDMeta {
		withoutClause = " WITHOUT ROWID"
	}
	script := fmt.Sprintf(`
import json, sqlite3, sys
db_path, build = sys.argv[1], sys.argv[2]
rows = json.load(sys.stdin)
conn = sqlite3.connect(db_path)
conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)%s;")
conn.execute("CREATE TABLE chroms (cid INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);")
conn.execute("CREATE TABLE rsids (rsid INTEGER PRIMARY KEY, cid INTEGER NOT NULL, pos INTEGER NOT NULL);")
chroms = {}
for rsid_s, chrom, pos_s in rows:
    cid = chroms.get(chrom)
    if cid is None:
        cid = len(chroms) + 1
        chroms[chrom] = cid
        conn.execute("INSERT INTO chroms (cid, name) VALUES (?, ?)", (cid, chrom))
    conn.execute("INSERT INTO rsids (rsid, cid, pos) VALUES (?, ?, ?)", (int(rsid_s), cid, int(pos_s)))
conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("schema_version", "1"))
conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("build", build))
conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("source", "dbSNP_b151_common"))
conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("count", str(len(rows))))
conn.commit()
conn.close()
`, withoutClause)
	cmd := exec.Command(python, "-c", script, dbPath, build)
	cmd.Stdin = bytes.NewReader(rowsJSON)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("create sqlite fixture: %v (%s)", err, string(out))
	}
}

func TestParseByteRange_SemanticsAndCaps(t *testing.T) {
	tests := []struct {
		name      string
		header    string
		size      int64
		bodyless  bool
		maxImp    int64
		wantOK    bool
		wantStart int64
		wantEnd   int64
		wantPart  bool
	}{
		{"whole small", "", 10, false, DefaultMaxImplicitReadBytes, true, 0, 9, false},
		{"whole over cap refused", "", DefaultMaxImplicitReadBytes + 1, false, DefaultMaxImplicitReadBytes, false, 0, 0, false},
		{"HEAD over cap allowed", "", DefaultMaxImplicitReadBytes + 1, true, DefaultMaxImplicitReadBytes, true, 0, DefaultMaxImplicitReadBytes, false},
		{"closed", "bytes=2-5", 10, false, DefaultMaxImplicitReadBytes, true, 2, 5, true},
		{"closed clamped", "bytes=8-99", 10, false, DefaultMaxImplicitReadBytes, true, 8, 9, true},
		{"suffix", "bytes=-3", 10, false, DefaultMaxImplicitReadBytes, true, 7, 9, true},
		{"open-ended", "bytes=8-", 10, false, DefaultMaxImplicitReadBytes, true, 8, 9, true},
		{"closed over 32MiB allowed", "bytes=0-34603007", 33 << 20, false, DefaultMaxImplicitReadBytes, true, 0, (33 << 20) - 1, true},
		{"open-ended over 32MiB refused", "bytes=0-", 33 << 20, false, DefaultMaxImplicitReadBytes, false, 0, 0, false},
		{"suffix over 32MiB refused", "bytes=-67108864", 4 << 30, false, DefaultMaxImplicitReadBytes, false, 0, 0, false},
		{"past end", "bytes=10-", 10, false, DefaultMaxImplicitReadBytes, false, 0, 0, false},
		{"reversed", "bytes=5-2", 10, false, DefaultMaxImplicitReadBytes, false, 0, 0, false},
		{"zero suffix", "bytes=-0", 10, false, DefaultMaxImplicitReadBytes, false, 0, 0, false},
		{"multi-range", "bytes=0-1,4-5", 10, false, DefaultMaxImplicitReadBytes, false, 0, 0, false},
		{"empty bounds", "bytes=-", 10, false, DefaultMaxImplicitReadBytes, false, 0, 0, false},
		{"non-numeric", "bytes=0-NaN", 10, false, DefaultMaxImplicitReadBytes, false, 0, 0, false},
		{"overflow", "bytes=99999999999999999-", 10, false, DefaultMaxImplicitReadBytes, false, 0, 0, false},
		{"wrong unit", "items=0-1", 10, false, DefaultMaxImplicitReadBytes, false, 0, 0, false},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, ok := ParseByteRange(tc.header, tc.size, tc.bodyless, tc.maxImp)
			if ok != tc.wantOK {
				t.Fatalf("ParseByteRange(%q, %d) ok=%v want %v", tc.header, tc.size, ok, tc.wantOK)
			}
			if ok && (got.Start != tc.wantStart || got.End != tc.wantEnd || got.Partial != tc.wantPart) {
				t.Fatalf("ParseByteRange(%q) = %+v want start=%d end=%d partial=%v", tc.header, got, tc.wantStart, tc.wantEnd, tc.wantPart)
			}
		})
	}
}

func TestGuardedViewerPath_And_ScopeConfinement(t *testing.T) {
	root := t.TempDir()
	lib := filepath.Join(root, "library")
	other := filepath.Join(root, "other")
	if err := os.MkdirAll(lib, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(other, 0o755); err != nil {
		t.Fatal(err)
	}
	bam := filepath.Join(lib, "reads.bam")
	secret := filepath.Join(root, "secret.bam")
	if err := os.WriteFile(bam, []byte("0123456789"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(secret, []byte("private"), 0o644); err != nil {
		t.Fatal(err)
	}

	// Missing root -> 403; missing file inside existing root -> 404.
	missingRoot := filepath.Join(lib, "optional")
	missingFile := filepath.Join(missingRoot, "reads.bam")
	_, err := GuardedViewerPath(missingFile, []string{missingRoot})
	var mp *MissingPathError
	if !errors.As(err, &mp) || mp.Status != http.StatusForbidden {
		t.Fatalf("expected 403 MissingPathError for missing root, got %v", err)
	}
	_, err = GuardedViewerPath(missingFile, []string{missingRoot, lib})
	if !errors.As(err, &mp) || mp.Status != http.StatusNotFound {
		t.Fatalf("expected 404 MissingPathError for missing file in valid root, got %v", err)
	}

	// Traversal, outside, directory, NUL, relative -> 403.
	for _, bad := range []string{secret, lib + "/../secret.bam", lib, bam + "\x00", "relative.bam"} {
		if _, err := GuardedViewerPath(bad, []string{lib}); err == nil {
			t.Fatalf("expected 403 for %q", bad)
		}
	}

	// Symlink escape -> 403.
	if runtime.GOOS != "windows" {
		escape := filepath.Join(lib, "escape.bam")
		if err := os.Symlink(secret, escape); err != nil {
			t.Fatal(err)
		}
		if _, err := GuardedViewerPath(escape, []string{lib}); err == nil {
			t.Fatalf("expected symlink escape to be refused")
		}

		// Scope pinning: index symlink inside same root permitted, cross-root symlink refused.
		sidecars := filepath.Join(lib, "indexes")
		if err := os.MkdirAll(sidecars, 0o755); err != nil {
			t.Fatal(err)
		}
		localIdx := filepath.Join(sidecars, "reads.bai")
		otherIdx := filepath.Join(other, "reads.bai")
		if err := os.WriteFile(localIdx, []byte("index"), 0o644); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(otherIdx, []byte("index"), 0o644); err != nil {
			t.Fatal(err)
		}
		linkIdx := bam + ".bai"
		if err := os.Symlink(localIdx, linkIdx); err != nil {
			t.Fatal(err)
		}

		canonLib, _ := filepath.EvalSymlinks(lib)
		canonOther, _ := filepath.EvalSymlinks(other)
		sc, err := NewScope([]string{canonLib, canonOther})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := sc.Authorize(linkIdx, true); err != nil {
			t.Fatalf("same-root index symlink should be allowed: %v", err)
		}
		if _, err := sc.Authorize(linkIdx, false); err == nil {
			t.Fatalf("primary file symlink must be refused even inside same root")
		}
		_ = os.Remove(linkIdx)
		if err := os.Symlink(otherIdx, linkIdx); err != nil {
			t.Fatal(err)
		}
		if _, err := sc.Authorize(linkIdx, true); err == nil {
			t.Fatalf("cross-root index symlink must be refused")
		}
	}
}

func TestFileStore_GrantServeRangeEvictionAndChangeDetection(t *testing.T) {
	root := t.TempDir()
	lib := filepath.Join(root, "lib")
	if err := os.MkdirAll(lib, 0o755); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(lib, "reads.bam")
	if err := os.WriteFile(file, []byte("0123456789"), 0o644); err != nil {
		t.Fatal(err)
	}

	var readsMu sync.Mutex
	var reads []ByteRead
	store := NewFileStore(func(r ByteRead) {
		readsMu.Lock()
		reads = append(reads, r)
		readsMu.Unlock()
	})

	grant, err := store.Grant([]string{file}, []string{lib}, "key1", nil, nil, nil)
	if err != nil {
		t.Fatalf("grant: %v", err)
	}
	urlPath := grant.URLs[file]
	token := grant.Headers[strings.ToLower(TokenHeader)]

	// Missing / wrong token -> 401.
	for _, hdr := range []string{"", "wrong"} {
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodGet, urlPath, nil)
		if hdr != "" {
			req.Header.Set(TokenHeader, hdr)
		}
		herr := store.Serve(rec, req, urlPath, []string{lib}, "key1")
		if herr == nil || herr.Status != http.StatusUnauthorized {
			t.Fatalf("token %q: got %v want 401", hdr, herr)
		}
	}

	// Wrong rootKey -> 401.
	{
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodGet, urlPath, nil)
		req.Header.Set(TokenHeader, token)
		herr := store.Serve(rec, req, urlPath, []string{lib}, "key2")
		if herr == nil || herr.Status != http.StatusUnauthorized {
			t.Fatalf("wrong rootKey: got %v want 401", herr)
		}
	}

	// Valid range GET -> 206.
	{
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodGet, urlPath, nil)
		req.Header.Set(TokenHeader, token)
		req.Header.Set("Range", "bytes=2-5")
		if herr := store.Serve(rec, req, urlPath, []string{lib}, "key1"); herr != nil {
			t.Fatalf("range serve: %v", herr)
		}
		if rec.Code != http.StatusPartialContent || rec.Body.String() != "2345" || rec.Header().Get("Content-Range") != "bytes 2-5/10" {
			t.Fatalf("unexpected 206 response: code=%d body=%q cr=%q", rec.Code, rec.Body.String(), rec.Header().Get("Content-Range"))
		}
	}

	// HEAD does not read bytes.
	readsMu.Lock()
	beforeHead := len(reads)
	readsMu.Unlock()
	{
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodHead, urlPath, nil)
		req.Header.Set(TokenHeader, token)
		if herr := store.Serve(rec, req, urlPath, []string{lib}, "key1"); herr != nil {
			t.Fatalf("HEAD serve: %v", herr)
		}
		if rec.Code != http.StatusOK || rec.Header().Get("Content-Length") != "10" || rec.Body.Len() != 0 {
			t.Fatalf("unexpected HEAD response: code=%d cl=%q body=%d", rec.Code, rec.Header().Get("Content-Length"), rec.Body.Len())
		}
	}
	readsMu.Lock()
	afterHead := len(reads)
	readsMu.Unlock()
	if afterHead != beforeHead {
		t.Fatalf("HEAD triggered read hook")
	}

	// Modifying file -> 409 Conflict.
	if err := os.WriteFile(file, []byte("0123456789changed"), 0o644); err != nil {
		t.Fatal(err)
	}
	{
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodGet, urlPath, nil)
		req.Header.Set(TokenHeader, token)
		herr := store.Serve(rec, req, urlPath, []string{lib}, "key1")
		if herr == nil || herr.Status != http.StatusConflict {
			t.Fatalf("modified file: got %v want 409", herr)
		}
	}

	// Bounded session limit (MaxSessions=8) evicts oldest grant.
	firstGrant, err := store.Grant([]string{file}, []string{lib}, "key1", nil, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	for i := 0; i < MaxSessions; i++ {
		if _, err := store.Grant([]string{file}, []string{lib}, "key1", nil, nil, nil); err != nil {
			t.Fatal(err)
		}
	}
	{
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodGet, firstGrant.URLs[file], nil)
		req.Header.Set(TokenHeader, firstGrant.Headers[strings.ToLower(TokenHeader)])
		herr := store.Serve(rec, req, firstGrant.URLs[file], []string{lib}, "key1")
		if herr == nil || herr.Status != http.StatusUnauthorized {
			t.Fatalf("evicted grant should return 401, got %v", herr)
		}
	}
}

func TestReferenceMetadata_And_LocusMapping(t *testing.T) {
	dir := t.TempDir()
	fasta := filepath.Join(dir, "ref.fa")
	if err := os.WriteFile(fasta+".fai", []byte("1\t249250621\t6\t60\t61\nMT\t16569\t1100\t60\t61\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	meta, err := ReferenceMetadata(fasta)
	if err != nil || meta == nil || meta.Build != "hg19" {
		t.Fatalf("expected hg19 metadata, got %+v err=%v", meta, err)
	}
	if loc, prob := ReferenceLocus("chr1:200-300", meta.Reference); prob != "" || loc != "1:200-300" {
		t.Fatalf("chr1 alias failed: loc=%q prob=%q", loc, prob)
	}
	if loc, prob := ReferenceLocus("rCRS:263-263", meta.Reference); prob != "" || loc != "MT:263-263" {
		t.Fatalf("rCRS mapping failed: loc=%q prob=%q", loc, prob)
	}
	if loc, prob := ReferenceLocus("chr1:249250600-249250700", meta.Reference); prob != "" || loc != "1:249250600-249250621" {
		t.Fatalf("end clip failed: loc=%q prob=%q", loc, prob)
	}
	if _, prob := ReferenceLocus("chr2:1-10", meta.Reference); prob != "locusNotFound" {
		t.Fatalf("missing contig should return locusNotFound, got %q", prob)
	}
	// 16,571 bp Yoruba chrM refused for rCRS:.
	meta.Reference["MT"] = 16571
	if _, prob := ReferenceLocus("rCRS:263-263", meta.Reference); prob != "mitoNotRcrs" {
		t.Fatalf("non-16569 chrM should return mitoNotRcrs, got %q", prob)
	}
}

func TestTrackValidation_BGZF_Tabix_BigWig_RealFixtures(t *testing.T) {
	fixturesDir, err := filepath.Abs(filepath.Join("..", "..", "..", "tests", "fixtures", "viewer_tracks"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(fixturesDir); err != nil {
		t.Skipf("viewer_tracks fixtures not found at %s", fixturesDir)
	}
	dir := t.TempDir()
	fasta := filepath.Join(dir, "ref.fa")
	if err := os.WriteFile(fasta+".fai", []byte("1\t3000\t3\t60\t61\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	names := []string{
		"panels.bed", "coverage.bedgraph",
		"panels.bed.gz", "coverage.bedgraph.gz",
		"csi-panels.bed.gz", "csi-coverage.bedgraph.gz",
		"coverage.bw",
	}
	paths := make([]string, len(names))
	for i, n := range names {
		paths[i] = filepath.Join(fixturesDir, n)
	}

	tracks, err := SupplementalTracks(context.Background(), paths, fasta, nil, nil)
	if err != nil {
		t.Fatalf("SupplementalTracks on real fixtures failed: %v", err)
	}
	if len(tracks) != len(names) {
		t.Fatalf("got %d tracks want %d", len(tracks), len(names))
	}

	// Mismatched reference contig (chr1 instead of 1) must report trackContigs for every format.
	if err := os.WriteFile(fasta+".fai", []byte("chr1\t3000\t3\t60\t61\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	for _, p := range paths {
		_, err := SupplementalTracks(context.Background(), []string{p}, fasta, nil, nil)
		var fe *FileError
		if !errors.As(err, &fe) || fe.Code != "trackContigs" {
			t.Fatalf("%s with chr1 ref: got %v want trackContigs", filepath.Base(p), err)
		}
	}

	// Plain gzip (not BGZF) with .tbi must fail with trackCompression.
	if err := os.WriteFile(fasta+".fai", []byte("1\t3000\t3\t60\t61\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	plainGz := filepath.Join(dir, "plain.bed.gz")
	var gzBuf bytes.Buffer
	zw := gzip.NewWriter(&gzBuf)
	_, _ = zw.Write([]byte("1\t10\t20\tx\n"))
	_ = zw.Close()
	if err := os.WriteFile(plainGz, gzBuf.Bytes(), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(plainGz+".tbi", minimalTabix(t, []string{"1"}, TabixPresetBed), 0o644); err != nil {
		t.Fatal(err)
	}
	_, err = SupplementalTracks(context.Background(), []string{plainGz}, fasta, nil, nil)
	var fe *FileError
	if !errors.As(err, &fe) || fe.Code != "trackCompression" {
		t.Fatalf("plain gzip: got %v want trackCompression", err)
	}
}

func TestOfflineAnnotations_Genes_Cytobands_Transcripts_Rsids_And_OnlineOnly(t *testing.T) {
	root := realViewerTempDir(t)
	refRoot := filepath.Join(root, "reference")
	downloads := filepath.Join(refRoot, "downloads")
	if err := os.MkdirAll(downloads, 0o755); err != nil {
		t.Fatal(err)
	}
	fasta := filepath.Join(refRoot, "hg38.fa")
	faiContent := "chr1\t248956422\t6\t60\t61\nchr19\t58617616\t6\t60\t61\nchrX\t156040895\t6\t60\t61\n"
	if err := os.WriteFile(fasta+".fai", []byte(faiContent), 0o644); err != nil {
		t.Fatal(err)
	}

	// Genes
	genesFile := filepath.Join(downloads, "genes_hg38.tsv")
	if err := os.WriteFile(genesFile, []byte("symbol\tchrom\tstart\tend\nAPOE\t19\t44905791\t44909393\nALTGENE\tchrUn_alt\t1\t10\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	genes, err := InstalledGenes(context.Background(), fasta, refRoot, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(genes.Features) != 1 || genes.Features[0].Name != "APOE" || genes.Features[0].Chr != "chr19" || genes.Features[0].Start != 44905790 {
		t.Fatalf("unexpected genes: %+v", genes)
	}
	if len(genes.Notices) != 1 || genes.Notices[0].Code != "geneContigsSkipped" {
		t.Fatalf("expected geneContigsSkipped notice, got %+v", genes.Notices)
	}

	// Cytobands
	cytoFile := filepath.Join(downloads, "cytobands_hg38.tsv")
	if err := os.WriteFile(cytoFile, []byte(cytobandTableForBuild("hg38")), 0o644); err != nil {
		t.Fatal(err)
	}
	cyto, err := InstalledCytobands(context.Background(), fasta, refRoot, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(cyto.Features) != 4 || len(cyto.Notices) != 1 || cyto.Notices[0].Code != "cytobandContigsSkipped" {
		t.Fatalf("unexpected cytobands: features=%d notices=%+v", len(cyto.Features), cyto.Notices)
	}

	// Annotations (dbSNP + PharmGKB TSV + ClinVar)
	dbsnp := filepath.Join(downloads, "dbsnp_common_hg38.vcf.gz")
	if err := os.WriteFile(dbsnp, minimalBGZF(t, "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n19\t44908684\trs429358\tT\tC\t.\t.\t.\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(dbsnp+".tbi", minimalTabix(t, []string{"1", "19", "X"}, TabixPresetVCF), 0o644); err != nil {
		t.Fatal(err)
	}
	pharmgkb := filepath.Join(downloads, "pharmgkb_hg38.tsv.gz")
	if err := os.WriteFile(pharmgkb, minimalBGZF(t, "#CHROM\tPOS\tREF\tALT\tPHARMGKB\nchr1\t1000\tA\tG\t1A:warfarin\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(pharmgkb+".tbi", minimalTabix(t, []string{"chr1"}, TabixPresetRsidTab), 0o644); err != nil {
		t.Fatal(err)
	}

	annots, err := InstalledAnnotations(context.Background(), fasta, refRoot, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(annots) != 2 || annots[0].Name != "dbSNP" || annots[1].Name != "PharmGKB" || annots[1].Format != "pharmgkb-tsv" {
		t.Fatalf("unexpected annotations: %+v", annots)
	}

	// Pure-Go SQLite rsID index with 5,000 rows (forces multi-page interior + leaf B-trees) & WITHOUT ROWID meta!
	rsidPath := filepath.Join(downloads, "dbsnp_common_hg38.rsid.sqlite")
	rows := make([][3]string, 0, 5003)
	for i := 1; i <= 5000; i++ {
		rows = append(rows, [3]string{strconv.Itoa(i * 10), "1", strconv.Itoa(1000 + i*100)})
	}
	rows = append(rows,
		[3]string{"429358", "19", "44908684"},
		[3]string{"1", "1", "10"},
		[3]string{"2002", "X", "156040880"},
	)
	buildTestRsidSQLite(t, rsidPath, "hg38", rows, true)

	status, idx, err := InstalledRsidIndex(context.Background(), fasta, refRoot, nil)
	if err != nil || !status.Available || idx == nil {
		t.Fatalf("expected available rsID index, got status=%+v idx=%v err=%v", status, idx, err)
	}

	// Lookup interior/leaf rsIDs and edge clamping!
	for _, tc := range []struct {
		query string
		locus string
		rsid  string
		prob  string
	}{
		{"RS429358", "chr19:44908635-44908734", "rs429358", ""},
		{"rs1", "chr1:1-100", "rs1", ""},
		{"rs2002", "chrX:156040796-156040895", "rs2002", ""},
		{"rs25000", "chr1:250951-251050", "rs25000", ""},
		{"rs404", "", "", "rsidNotFound"},
		{"APOE", "", "", "invalidLocus"},
	} {
		res := LookupRsid(idx, tc.query, []string{refRoot})
		if res.Problem != tc.prob || res.Locus != tc.locus || res.Rsid != tc.rsid {
			t.Fatalf("LookupRsid(%q) = %+v want locus=%q rsid=%q prob=%q", tc.query, res, tc.locus, tc.rsid, tc.prob)
		}
	}

	// Online-only check prevents opening optional files at all!
	onlineAll := func(_ context.Context, _ string) (bool, error) { return true, nil }
	gOff, err := InstalledGenes(context.Background(), fasta, refRoot, onlineAll)
	if err != nil || len(gOff.Features) != 0 || gOff.Notices[0].Code != "geneMapMissing" {
		t.Fatalf("online-only genes should emit geneMapMissing, got %+v err=%v", gOff, err)
	}
	cOff, err := InstalledCytobands(context.Background(), fasta, refRoot, onlineAll)
	if err != nil || len(cOff.Features) != 0 || cOff.Notices[0].Code != "cytobandMissing" {
		t.Fatalf("online-only cytobands should emit cytobandMissing, got %+v err=%v", cOff, err)
	}
	aOff, err := InstalledAnnotations(context.Background(), fasta, refRoot, onlineAll)
	if err != nil || len(aOff) != 0 {
		t.Fatalf("online-only annotations should be omitted, got %+v err=%v", aOff, err)
	}
	rOff, rIdxOff, err := InstalledRsidIndex(context.Background(), fasta, refRoot, onlineAll)
	if err != nil || rOff.Available || rIdxOff != nil || rOff.Notices[0].Code != "rsidMissing" {
		t.Fatalf("online-only rsids should emit rsidMissing, got %+v err=%v", rOff, err)
	}
}

func TestRemoteViewer_ConnectionConcurrency_Redirects_ChunkingAndRevocation(t *testing.T) {
	root := t.TempDir()
	remoteToken := "abcdefghijklmnopqrstuvwxyz0123456789ABCDEF"
	fileData := []byte("0123456789")
	indexData := []byte("index")
	fastaData := []byte(">chr1\nACGT\n")
	faiData := []byte("chr1\t4\t6\t4\t5\n")

	var mu sync.Mutex
	files := map[string][]byte{
		"/allowed/sample.bam":     fileData,
		"/allowed/sample.bam.bai": indexData,
		"/allowed/ref.fa":         fastaData,
		"/allowed/ref.fa.fai":     faiData,
	}
	var redirect atomic.Bool
	var unavailable atomic.Bool
	var version atomic.Int64
	var replaceAfterRead atomic.Bool
	var nextRangeAfterReplacement atomic.Bool
	var reqCount atomic.Int64
	var lastCookie atomic.Value
	lastCookie.Store("")

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+remoteToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		if r.URL.Path != "/v1/viewer-file" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		reqCount.Add(1)
		lastCookie.Store(r.Header.Get("Cookie"))
		if redirect.Load() {
			w.Header().Set("Location", "/unapproved")
			w.WriteHeader(http.StatusFound)
			return
		}
		if unavailable.Load() {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		mu.Lock()
		data, ok := files[r.URL.Query().Get("path")]
		mu.Unlock()
		if !ok {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		rng := r.Header.Get("Range")
		start, end := int64(0), int64(len(data)-1)
		partial := false
		if rng != "" {
			br, valid := ParseByteRange(rng, int64(len(data)), false, 0)
			if !valid {
				w.Header().Set("Content-Range", fmt.Sprintf("bytes */%d", len(data)))
				w.Header().Set("Content-Length", "0")
				w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
				return
			}
			start, end, partial = br.Start, br.End, true
		}
		if r.Method == http.MethodGet && end-start+1 > upstreamRangeBytes {
			w.Header().Set("Content-Range", fmt.Sprintf("bytes */%d", len(data)))
			w.Header().Set("Content-Length", "0")
			w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
			return
		}
		if version.Load() > 0 && r.Method == http.MethodGet && start > 4 {
			nextRangeAfterReplacement.Store(true)
		}
		w.Header().Set("ETag", fmt.Sprintf(`"v-%d"`, version.Load()))
		w.Header().Set("Content-Length", strconv.FormatInt(end-start+1, 10))
		if partial {
			w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", start, end, len(data)))
			w.WriteHeader(http.StatusPartialContent)
		} else {
			w.WriteHeader(http.StatusOK)
		}
		if r.Method != http.MethodHead {
			_, _ = w.Write(data[start : end+1])
			if replaceAfterRead.Swap(false) {
				version.Add(1)
			}
		}
	}))
	defer upstream.Close()

	opCfg := filepath.Join(root, "operator.toml")
	if err := os.WriteFile(opCfg, []byte(fmt.Sprintf("url = %q\ntoken = %q\n", upstream.URL+"/v1", remoteToken)), 0o600); err != nil {
		t.Fatal(err)
	}
	privateCfg := filepath.Join(root, "private", "config.toml")
	conn := NewRemoteConnection(privateCfg)
	rv := NewRemoteViewer(conn)
	defer rv.Close()

	// Import credentials and verify concurrent Status() shares one stable UUID without calling upstream.
	gen, herr := rv.BeginImport("owner1")
	if herr != nil {
		t.Fatalf("BeginImport: %v", herr)
	}
	status, herr := conn.Import(opCfg, gen)
	conn.FinishImport("owner1")
	if herr != nil || status.ID == "" || status.Destination != upstream.URL+"/v1" {
		t.Fatalf("Import: status=%+v herr=%v", status, herr)
	}
	if reqCount.Load() != 0 {
		t.Fatalf("import must not contact upstream")
	}

	reloaded := NewRemoteConnection(privateCfg)
	var wg sync.WaitGroup
	ids := make([]string, 16)
	for i := range ids {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			st, _ := reloaded.Status()
			ids[idx] = st.ID
		}(i)
	}
	wg.Wait()
	for i := 1; i < len(ids); i++ {
		if ids[i] == "" || ids[i] != ids[0] {
			t.Fatalf("concurrent Status() returned inconsistent IDs: %v", ids)
		}
	}

	// Consent required -> 403 remoteConsentRequired.
	if _, herr := rv.Open(context.Background(), "open1", status.ID, "/allowed/sample.bam", "/allowed/sample.bam.bai", "/allowed/ref.fa", "chr1:1-4", false); herr == nil || herr.Status != http.StatusForbidden || herr.Message != "remoteConsentRequired" {
		t.Fatalf("unconfirmed open: got %v want 403 remoteConsentRequired", herr)
	}

	// Traversal / UNC / relative paths refused before any upstream request.
	for _, bad := range []string{"/allowed/../secret.bam", "//host/a.bam", `\\host\share\a.bam`, "relative.bam"} {
		if _, herr := rv.Open(context.Background(), "open-bad", status.ID, bad, "/allowed/sample.bam.bai", "/allowed/ref.fa", "chr1:1-4", true); herr == nil || herr.Status != http.StatusForbidden || herr.Message != "remotePathInvalid" {
			t.Fatalf("bad path %q: got %v want 403 remotePathInvalid", bad, herr)
		}
	}
	if reqCount.Load() != 0 {
		t.Fatalf("rejected opens must make zero upstream requests, got %d", reqCount.Load())
	}

	// Redirect refusal: upstream 302 must fail with 502 and never follow redirect.
	redirect.Store(true)
	if _, herr := rv.Open(context.Background(), "open-redir", status.ID, "/allowed/sample.bam", "/allowed/sample.bam.bai", "/allowed/ref.fa", "chr1:1-4", true); herr == nil || herr.Status != http.StatusBadGateway {
		t.Fatalf("redirect: got %v want 502", herr)
	}
	if reqCount.Load() != 1 {
		t.Fatalf("redirect should only hit upstream once, got %d", reqCount.Load())
	}
	redirect.Store(false)

	// Open valid session and verify range serving + no cookie forwarding.
	sess, herr := rv.Open(context.Background(), "open-ok", status.ID, "/allowed/sample.bam", "/allowed/sample.bam.bai", "/allowed/ref.fa", "chr1:1-4", true)
	if herr != nil || sess == nil {
		t.Fatalf("Open failed: %v", herr)
	}
	trk := sess.Files.Tracks[0]
	token := trk.Headers[strings.ToLower(TokenHeader)]

	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, trk.URL, nil)
	req.Header.Set(TokenHeader, token)
	req.Header.Set("Range", "bytes=2-5")
	req.Header.Set("Cookie", "secret=do-not-forward")
	if herr := rv.Serve(rec, req, trk.URL); herr != nil {
		t.Fatalf("Serve range: %v", herr)
	}
	if rec.Code != http.StatusPartialContent || rec.Body.String() != "2345" {
		t.Fatalf("unexpected remote range response: code=%d body=%q", rec.Code, rec.Body.String())
	}
	if lastCookie.Load().(string) != "" {
		t.Fatalf("cookie leaked to remote upstream: %q", lastCookie.Load().(string))
	}

	// Upstream file size change -> 502 remoteFileChanged.
	mu.Lock()
	files["/allowed/sample.bam"] = []byte("0123456789extra")
	mu.Unlock()
	{
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodGet, trk.URL, nil)
		req.Header.Set(TokenHeader, token)
		req.Header.Set("Range", "bytes=0-4")
		herr := rv.Serve(rec, req, trk.URL)
		if herr == nil || herr.Status != http.StatusBadGateway || herr.Message != "remoteFileChanged" {
			t.Fatalf("changed size: got %v want 502 remoteFileChanged", herr)
		}
	}

	// Upstream outage -> 502 remoteUnavailable (not remoteFileChanged).
	unavailable.Store(true)
	{
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodGet, trk.URL, nil)
		req.Header.Set(TokenHeader, token)
		req.Header.Set("Range", "bytes=0-4")
		herr := rv.Serve(rec, req, trk.URL)
		if herr == nil || herr.Status != http.StatusBadGateway || herr.Message != "remoteUnavailable" {
			t.Fatalf("outage: got %v want 502 remoteUnavailable", herr)
		}
	}
	unavailable.Store(false)

	// Large >64 MiB chunked range streams cleanly across CLI cap and aborts on ETag change!
	largeSize := int(upstreamRangeBytes) + 16
	largeBuf := make([]byte, largeSize)
	copy(largeBuf[largeSize-4:], "last")
	mu.Lock()
	files["/allowed/sample.bam"] = largeBuf
	mu.Unlock()
	largeSess, herr := rv.Open(context.Background(), "open-large", status.ID, "/allowed/sample.bam", "/allowed/sample.bam.bai", "/allowed/ref.fa", "chr1:1-4", true)
	if herr != nil {
		t.Fatalf("open large: %v", herr)
	}
	largeTrk := largeSess.Files.Tracks[0]
	largeToken := largeTrk.Headers[strings.ToLower(TokenHeader)]

	proxySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if herr := rv.Serve(w, r, r.URL.Path); herr != nil {
			w.WriteHeader(herr.Status)
		}
	}))
	defer proxySrv.Close()

	readLarge := func() (*http.Response, error) {
		req, _ := http.NewRequest(http.MethodGet, proxySrv.URL+largeTrk.URL, nil)
		req.Header.Set(TokenHeader, largeToken)
		req.Header.Set("Range", fmt.Sprintf("bytes=4-%d", largeSize-1))
		return http.DefaultClient.Do(req)
	}
	func() {
		resp, err := readLarge()
		if err != nil {
			t.Fatalf("readLarge: %v", err)
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusPartialContent {
			t.Fatalf("large status=%d want 206", resp.StatusCode)
		}
		var gotLen int64
		var tail [4]byte
		buf := make([]byte, 64<<10)
		for {
			n, rerr := resp.Body.Read(buf)
			if n > 0 {
				gotLen += int64(n)
				if n >= 4 {
					copy(tail[:], buf[n-4:n])
				} else {
					copy(tail[:], append(tail[n:], buf[:n]...))
				}
			}
			if rerr == io.EOF {
				break
			}
			if rerr != nil {
				t.Fatalf("readLarge body: %v", rerr)
			}
		}

		if gotLen != int64(largeSize-4) || string(tail[:]) != "last" {
			t.Fatalf("large stream mismatch: len=%d tail=%q", gotLen, string(tail[:]))
		}

	}()

	// Mid-stream ETag replacement aborts the chunked transfer so client never gets mixed versions!
	replaceAfterRead.Store(true)
	resp2, err := readLarge()
	if err != nil {
		t.Fatalf("replacement read headers: %v", err)
	}
	func() {
		defer resp2.Body.Close()
		received, readErr := io.Copy(io.Discard, resp2.Body)
		if received == 0 {
			t.Fatal("replacement stream did not deliver the first chunk")
		}
		if readErr == nil {
			t.Fatal("expected aborted stream on mid-stream ETag change")
		}
	}()
	if version.Load() == 0 || !nextRangeAfterReplacement.Load() {
		t.Fatal("replacement abort was not preceded by an ETag change and next range request")
	}

	// Revoke & Forget invalidate active grants.
	rv.Revoke(sess.ID)
	{
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodGet, trk.URL, nil)
		req.Header.Set(TokenHeader, token)
		if herr := rv.Serve(rec, req, trk.URL); herr == nil || herr.Status != http.StatusUnauthorized {
			t.Fatalf("revoked grant should return 401, got %v", herr)
		}
	}
	rv.RevokeAll()
	conn.Forget()
	if _, err := os.Stat(privateCfg); !os.IsNotExist(err) {
		t.Fatalf("Forget must remove private config file, got err=%v", err)
	}
}

func TestRecordedTime_MicrosecondDrift(t *testing.T) {
	ts := time.Unix(1_700_000_000, 123_456_000).UTC()
	iso := ts.Format("2006-01-02T15:04:05.000000Z")
	rec, ok := RecordedTime(iso)
	if !ok {
		t.Fatalf("RecordedTime failed for %q", iso)
	}
	if !MatchesRecordedMtime(ts.UnixNano(), rec, true) {
		t.Fatalf("exact timestamp should match")
	}
	if !MatchesRecordedMtime(ts.UnixNano()+900, rec, true) {
		t.Fatalf("900ns drift should match")
	}
	if MatchesRecordedMtime(ts.UnixNano()+110_000, rec, true) {
		t.Fatalf("110us drift within same ms must NOT match")
	}
}

// TestInterleavingRemoteConnectionCancelledImportPreservesSavedConfig deterministically
// forces CancelImport and superseding BeginImport right before persistImportedAddressLocked
// commits its temp file over configFile, proving an aborted replacement never clobbers or
// deletes an already-saved active remote connection on disk (#2294).
func TestInterleavingRemoteConnectionCancelledImportPreservesSavedConfig(t *testing.T) {
	writeCfg := func(path, urlStr, tok string) {
		t.Helper()
		content := fmt.Sprintf("url = %q\ntoken = %q\n", urlStr, tok)
		if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
			t.Fatalf("write %s: %v", path, err)
		}
	}
	const (
		url1 = "https://saved-one.example.test/v1"
		tok1 = "saved_token_one_abcdefghijklmnopqrstuvwxyz0123"
		url2 = "https://aborted-two.example.test/v1"
		tok2 = "aborted_token_two_abcdefghijklmnopqrstuvwxyz45"
	)

	for _, tc := range []struct {
		name      string
		intervene func(rc *RemoteConnection, owner string)
	}{
		{
			name: "cancel-before-rename",
			intervene: func(rc *RemoteConnection, owner string) {
				rc.CancelImport(owner)
			},
		},
		{
			name: "superseded-by-second-import-before-rename",
			intervene: func(rc *RemoteConnection, _ string) {
				if _, herr := rc.BeginImport("owner-b"); herr != nil {
					t.Errorf("superseding BeginImport failed: %v", herr)
				}
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tmp := t.TempDir()
			privateCfg := filepath.Join(tmp, "private", "remote.toml")
			src1 := filepath.Join(tmp, "src1.toml")
			src2 := filepath.Join(tmp, "src2.toml")
			writeCfg(src1, url1, tok1)
			writeCfg(src2, url2, tok2)

			rc := NewRemoteConnection(privateCfg)
			gen1, herr := rc.BeginImport("init-owner")
			if herr != nil {
				t.Fatalf("initial BeginImport: %v", herr)
			}
			st1, herr := rc.Import(src1, gen1)
			if herr != nil || st1.Destination != url1 {
				t.Fatalf("initial Import: st=%+v err=%v", st1, herr)
			}
			rc.FinishImport("init-owner")

			gen2, herr := rc.BeginImport("owner-a")
			if herr != nil {
				t.Fatalf("second BeginImport: %v", herr)
			}
			rc.beforeRenameHook = func() {
				tc.intervene(rc, "owner-a")
			}
			_, herr = rc.Import(src2, gen2)
			rc.beforeRenameHook = nil
			if herr == nil || herr.Status != http.StatusConflict {
				t.Fatalf("expected 409 remoteConnectionChanged for invalidated import, got %v", herr)
			}

			// Active in-memory status must still be C1.
			got, herr := rc.Status()
			if herr != nil || got.Destination != url1 || got.ID != st1.ID {
				t.Fatalf("in-memory status corrupted: got=%+v err=%v want=%+v", got, herr, st1)
			}
			// Reloading from disk (simulating daemon restart) must still find C1 intact.
			reloaded := NewRemoteConnection(privateCfg)
			diskStatus, herr := reloaded.Status()
			if herr != nil || diskStatus.Destination != url1 {
				t.Fatalf("aborted import destroyed persisted config on disk: got=%+v err=%v want=%q", diskStatus, herr, url1)
			}
		})
	}
}

// TestInterleavingRemoteViewerBeginImportVsRevoke proves that a concurrent Revoke(owner)
// racing with BeginImport(owner) can never leave a revoked owner with a live import
// generation that succeeds in Connection.Import (#2294).
func TestInterleavingRemoteViewerBeginImportVsRevoke(t *testing.T) {
	tmp := t.TempDir()
	srcCfg := filepath.Join(tmp, "import.toml")
	if err := os.WriteFile(srcCfg, []byte("url = \"https://revoked.example.test/v1\"\ntoken = \"revoked_owner_token_abcdefghijklmnopqrstuvwxyz\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	t.Run("revoke-between-check-and-register", func(t *testing.T) {
		rc := NewRemoteConnection(filepath.Join(tmp, "det", "remote.toml"))
		rv := NewRemoteViewer(rc)
		defer rv.Close()

		const owner = "req-revoked-det"
		revokeDone := make(chan struct{})
		rv.beforeBeginImportHook = func() {
			// Hook fires strictly between the rv.revoked[owner] check and Connection.BeginImport.
			// If rv.mu were ever released across that boundary, TryLock() succeeds and we run
			// Revoke(owner) synchronously in the TOCTOU window so Connection.Import fails the test!
			if rv.mu.TryLock() {
				rv.mu.Unlock()
				rv.Revoke(owner)
				close(revokeDone)
				return
			}
			// Fixed path: rv.mu is held across check + registration; launch Revoke(owner) to
			// contend on rv.mu and cancel the registered import immediately upon unlock.
			go func() {
				defer close(revokeDone)
				rv.Revoke(owner)
			}()
		}
		gen, herr := rv.BeginImport(owner)
		rv.beforeBeginImportHook = nil
		<-revokeDone
		if herr == nil {
			defer rc.FinishImport(owner)
			if st, ierr := rc.Import(srcCfg, gen); ierr == nil {
				t.Fatalf("revoked owner succeeded in Connection.Import: %+v", st)
			}
		} else if herr.Status != http.StatusUnauthorized {
			t.Fatalf("expected 401 remoteGrantExpired, got %v", herr)
		}

		// Subsequent BeginImport for the already-revoked owner must immediately fail with 401.
		if _, aherr := rv.BeginImport(owner); aherr == nil || aherr.Status != http.StatusUnauthorized {
			t.Fatalf("expected 401 for already-revoked owner, got %v", aherr)
		}
	})

	t.Run("concurrent-barrier-race", func(t *testing.T) {
		const rounds = 20
		for round := range rounds {
			rc := NewRemoteConnection(filepath.Join(tmp, fmt.Sprintf("r%d", round), "remote.toml"))
			rv := NewRemoteViewer(rc)
			owner := fmt.Sprintf("req-race-%d", round)

			start := make(chan struct{})
			var (
				gen  uint64
				herr *auth.HTTPError
				wg   sync.WaitGroup
			)
			wg.Add(2)
			go func() {
				defer wg.Done()
				<-start
				gen, herr = rv.BeginImport(owner)
			}()
			go func() {
				defer wg.Done()
				<-start
				rv.Revoke(owner)
			}()
			close(start)
			wg.Wait()

			if herr == nil {
				_, ierr := rc.Import(srcCfg, gen)
				rc.FinishImport(owner)
				if ierr == nil {
					rv.Close()
					t.Fatalf("round %d: revoked owner committed Import with gen=%d", round, gen)
				}
			}
			rv.Close()
		}
	})
}

// TestInterleavingFileStoreGrantEvictionServeAndRevoke exercises concurrent FileStore
// session grants exceeding MaxSessions (FIFO eviction), byte-range Serve/PrecheckRequest/
// RsidIndexFor reads, Revoke, and deterministic clock expiry under a channel barrier.
func TestInterleavingFileStoreGrantEvictionServeAndRevoke(t *testing.T) {
	tmp := t.TempDir()
	refDir := filepath.Join(tmp, "refs")
	if err := os.MkdirAll(refDir, 0o755); err != nil {
		t.Fatal(err)
	}
	payload := bytes.Repeat([]byte("ACGT0123456789\n"), 256)
	refFile := filepath.Join(refDir, "ref.fa")
	if err := os.WriteFile(refFile, payload, 0o600); err != nil {
		t.Fatal(err)
	}

	var clockMu sync.Mutex
	curTime := time.Date(2026, 5, 1, 12, 0, 0, 0, time.UTC)
	fs := NewFileStore(nil)
	fs.now = func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		return curTime
	}
	noOnline := func(context.Context, string) (bool, error) { return false, nil }

	// Seed an initial session that will be revoked concurrently while another stays live.
	seedGrant, err := fs.GrantWithOptions(context.Background(), GrantOptions{
		ReferenceFiles:  []string{refFile},
		Roots:           []string{refDir},
		RootKey:         "rk-1",
		CheckOnlineOnly: noOnline,
	})
	if err != nil {
		t.Fatalf("seed GrantWithOptions: %v", err)
	}
	seedURL := seedGrant.URLs[refFile]
	seedTok := seedGrant.Headers[strings.ToLower(TokenHeader)]

	const grantWorkers = MaxSessions + 4
	grants := make([]*GrantResult, grantWorkers)
	grantErrs := make([]error, grantWorkers)

	start := make(chan struct{})
	var wg sync.WaitGroup

	// Concurrent grants exceeding MaxSessions force FIFO eviction under fs.mu.
	for i := range grantWorkers {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			<-start
			grants[idx], grantErrs[idx] = fs.GrantWithOptions(context.Background(), GrantOptions{
				ReferenceFiles:  []string{refFile},
				Roots:           []string{refDir},
				RootKey:         "rk-1",
				CheckOnlineOnly: noOnline,
			})
		}(i)
	}

	// Concurrent Serve, PrecheckRequest, RsidIndexFor, and Revoke on the seed session.
	for range 4 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			req := httptest.NewRequest(http.MethodGet, seedURL, nil)
			req.Header.Set(TokenHeader, seedTok)
			req.Header.Set("Range", "bytes=0-15")
			rec := httptest.NewRecorder()
			herr := fs.Serve(rec, req, seedURL, []string{refDir}, "rk-1")
			if herr == nil {
				if rec.Code != http.StatusPartialContent || !bytes.Equal(rec.Body.Bytes(), payload[:16]) {
					t.Errorf("unexpected Serve response: code=%d body=%q", rec.Code, rec.Body.Bytes())
				}
			} else if herr.Status != http.StatusUnauthorized {
				t.Errorf("expected 401 on revoked/evicted seed grant, got %v", herr)
			}
			_ = fs.PrecheckRequest(req, seedURL)
			_ = fs.RsidIndexFor(seedGrant.ID, "rk-1")
		}()
	}
	wg.Add(1)
	go func() {
		defer wg.Done()
		<-start
		fs.Revoke(seedGrant.ID)
	}()

	close(start)
	wg.Wait()

	for i, gerr := range grantErrs {
		if gerr != nil {
			t.Fatalf("grant worker %d failed: %v", i, gerr)
		}
	}

	fs.mu.Lock()
	activeCount := len(fs.sessions)
	orderCopy := append([]string(nil), fs.order...)
	fs.mu.Unlock()
	if activeCount != MaxSessions || len(orderCopy) != MaxSessions {
		t.Fatalf("FileStore session cap/order invariant broken: sessions=%d order=%d want=%d", activeCount, len(orderCopy), MaxSessions)
	}
	// Verify every surviving ID in fs.order passes PrecheckRequest and every evicted grant gets 401.
	survivors := make(map[string]struct{}, len(orderCopy))
	for _, id := range orderCopy {
		survivors[id] = struct{}{}
	}
	evictedCount := 0
	for _, g := range grants {
		u := g.URLs[refFile]
		r := httptest.NewRequest(http.MethodGet, u, nil)
		r.Header.Set(TokenHeader, g.Headers[strings.ToLower(TokenHeader)])
		herr := fs.PrecheckRequest(r, u)
		if _, alive := survivors[g.ID]; alive {
			if herr != nil {
				t.Fatalf("expected surviving grant %s to pass PrecheckRequest, got %v", g.ID, herr)
			}
		} else {
			evictedCount++
			if herr == nil || herr.Status != http.StatusUnauthorized {
				t.Fatalf("expected evicted grant %s to fail with 401, got %v", g.ID, herr)
			}
		}
	}
	if evictedCount != grantWorkers-MaxSessions {
		t.Fatalf("expected %d evicted grants, got %d", grantWorkers-MaxSessions, evictedCount)
	}

	// Deterministic FIFO order verification: 2 more grants must evict exact orderCopy[0..1]
	// and leave orderCopy[2:] followed by the 2 newest grant IDs.
	extra := make([]*GrantResult, 2)
	for i := range 2 {
		g, gerr := fs.GrantWithOptions(context.Background(), GrantOptions{
			ReferenceFiles:  []string{refFile},
			Roots:           []string{refDir},
			RootKey:         "rk-1",
			CheckOnlineOnly: noOnline,
		})
		if gerr != nil {
			t.Fatalf("FIFO GrantWithOptions %d: %v", i, gerr)
		}
		extra[i] = g
		grants = append(grants, g)
	}
	wantOrder := append(append([]string(nil), orderCopy[2:]...), extra[0].ID, extra[1].ID)
	fs.mu.Lock()
	gotOrder := append([]string(nil), fs.order...)
	fs.mu.Unlock()
	if strings.Join(gotOrder, ",") != strings.Join(wantOrder, ",") {
		t.Fatalf("FIFO survivor order mismatch: got %v, want %v", gotOrder, wantOrder)
	}

	// Revoked seed session must now deterministically fail PrecheckRequest with 401.
	req := httptest.NewRequest(http.MethodGet, seedURL, nil)
	req.Header.Set(TokenHeader, seedTok)
	if herr := fs.PrecheckRequest(req, seedURL); herr == nil || herr.Status != http.StatusUnauthorized {
		t.Fatalf("expected 401 for revoked seed session, got %v", herr)
	}

	// Advancing deterministic clock past DefaultIdleLifetime must expire all remaining grants.
	clockMu.Lock()
	curTime = curTime.Add(DefaultIdleLifetime + time.Second)
	clockMu.Unlock()
	for _, g := range grants {
		u := g.URLs[refFile]
		r := httptest.NewRequest(http.MethodGet, u, nil)
		r.Header.Set(TokenHeader, g.Headers[strings.ToLower(TokenHeader)])
		if herr := fs.PrecheckRequest(r, u); herr == nil || herr.Status != http.StatusUnauthorized {
			t.Fatalf("expected 401 after idle expiry for session %s, got %v", g.ID, herr)
		}
	}
	fs.mu.Lock()
	afterExpiry := len(fs.sessions)
	fs.mu.Unlock()
	if afterExpiry != 0 {
		t.Fatalf("expected 0 sessions after idle expiry, got %d", afterExpiry)
	}
}

// realViewerTempDir supplies the canonical root required by no-follow access.
func realViewerTempDir(t *testing.T) string {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return root
}

// TestRemoteStatusReadOverlappedByOtherActions pins what a first read of the saved connection
// leaves behind when another action runs before the read is stored (#3031): an import that is
// then cancelled must not lose the saved server, and Forget must not be undone.
func TestRemoteStatusReadOverlappedByOtherActions(t *testing.T) {
	const saved = "https://saved.example.test/v1"
	for _, tc := range []struct {
		name string
		act  func(t *testing.T, rc *RemoteConnection)
		want string
	}{
		{"import begins and its picker is cancelled", func(t *testing.T, rc *RemoteConnection) {
			if _, herr := rc.BeginImport("owner"); herr != nil {
				t.Fatalf("BeginImport: %v", herr)
			}
		}, saved},
		{"forget", func(t *testing.T, rc *RemoteConnection) {
			// Forget settles the connection in memory, then waits for the read before deleting the file.
			forgotten := make(chan *auth.HTTPError, 1)
			go func() { forgotten <- rc.Forget() }()
			t.Cleanup(func() {
				if herr := <-forgotten; herr != nil {
					t.Errorf("Forget: %v", herr)
				}
			})
			for settled := false; !settled; runtime.Gosched() {
				rc.stateMu.Lock()
				settled = rc.loaded
				rc.stateMu.Unlock()
			}
		}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := filepath.Join(t.TempDir(), "remote.toml")
			content := fmt.Sprintf("url = %q\ntoken = %q\n", saved, "saved_token_abcdefghijklmnopqrstuvwxyz0123456")
			if err := os.WriteFile(cfg, []byte(content), 0o600); err != nil {
				t.Fatal(err)
			}
			rc := NewRemoteConnection(cfg)
			rc.afterReadHook = func() { tc.act(t, rc) }
			first, herr := rc.Status()
			if herr != nil || first.Destination != tc.want {
				t.Fatalf("status during the action = %+v, %v; want destination %q", first, herr, tc.want)
			}
			rc.afterReadHook = nil
			// The import route answers a cancelled picker with Status, then finishes the import.
			after, herr := rc.Status()
			rc.FinishImport("owner")
			if herr != nil || after != first {
				t.Fatalf("status after the action = %+v, %v; want %+v", after, herr, first)
			}
		})
	}
}

func TestRsidValidationRejectsUnsearchableTables(t *testing.T) {
	python, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Fatal(err)
	}
	for _, table := range []string{"rsids", "chroms"} {
		t.Run(table, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "rsids.sqlite")
			buildTestRsidSQLite(t, path, "hg38", [][3]string{{"1", "chr1", "100"}}, true)
			script := `import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
table = sys.argv[2]
schema = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
conn.execute("ALTER TABLE " + table + " RENAME TO old_table")
conn.execute(schema + " WITHOUT ROWID")
conn.execute("INSERT INTO " + table + " SELECT * FROM old_table")
conn.execute("DROP TABLE old_table")
conn.commit()
`
			if out, err := exec.Command(python, "-c", script, path, table).CombinedOutput(); err != nil {
				t.Fatalf("fixture: %v %s", err, out)
			}
			if isValidRsidDatabase(path, "hg38") {
				t.Fatal("unsearchable WITHOUT ROWID table accepted")
			}
		})
	}
}
