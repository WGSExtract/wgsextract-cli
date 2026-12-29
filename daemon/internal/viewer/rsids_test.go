package viewer

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

func TestInstalledRsidIndexFindsT2TIndexForCHM13(t *testing.T) {
	refRoot := realViewerTempDir(t)
	downloads := filepath.Join(refRoot, "downloads")
	if err := os.MkdirAll(downloads, 0o755); err != nil {
		t.Fatal(err)
	}
	fasta := filepath.Join(refRoot, "chm13v2.0.fa")
	if err := os.WriteFile(fasta+".fai", []byte("chr1\t248387328\t6\t60\t61\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	status, idx, err := InstalledRsidIndex(context.Background(), fasta, refRoot, nil)
	if err != nil || status.Available || idx != nil {
		t.Fatalf("missing index: status=%+v idx=%+v err=%v", status, idx, err)
	}
	if len(status.Notices) != 1 || status.Notices[0].Code != "rsidMissing" || status.Notices[0].Build != "T2T-CHM13" {
		t.Fatalf("missing index notices: %+v", status.Notices)
	}

	buildTestRsidSQLite(t, filepath.Join(downloads, "dbsnp_common_t2t.rsid.sqlite"), "t2t", [][3]string{{"7", "1", "5000"}}, true)
	status, idx, err = InstalledRsidIndex(context.Background(), fasta, refRoot, nil)
	if err != nil || !status.Available || status.Build != "t2t" || idx == nil {
		t.Fatalf("installed index: status=%+v idx=%+v err=%v", status, idx, err)
	}
	if found := LookupRsid(idx, "rs7", []string{refRoot}); found.Problem != "" || found.Locus != "chr1:4951-5050" {
		t.Fatalf("lookup: %+v", found)
	}
}

func TestLookupRsidMicroarrayReadFailure(t *testing.T) {
	root, path := microarrayLookupTable(t)
	index := &RsidIndex{Path: filepath.Join(root, "dbsnp.sqlite"), Build: "hg19", Reference: map[string]int64{"chr1": 1000}}
	buildTestRsidSQLite(t, index.Path, index.Build, [][3]string{{"7", "chr1", "500"}}, true)
	if got := LookupRsid(index, "rs12345", []string{root}); got.Problem != "" || got.Locus != "chr1:73-173" {
		t.Fatalf("resident fallback: %+v", got)
	}
	if got := LookupRsid(index, "rs99999", []string{root}); got.Problem != "rsidNotFound" {
		t.Fatalf("absent fallback: %+v", got)
	}
	if err := os.WriteFile(path, []byte("invalid gzip"), 0600); err != nil {
		t.Fatal(err)
	}
	if got := LookupRsid(index, "rs12345", []string{root}); got.Problem != "rsidSearchUnavailable" || got.Locus != "" {
		t.Fatalf("failed microarray fallback reported as rsID absence: %+v", got)
	}
}
