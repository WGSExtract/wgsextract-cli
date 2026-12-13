package viewer

import (
	"context"
	"errors"
	"fmt"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
)

const (
	rsidWindowBp   int64 = 100
	rsidHalfWindow int64 = 49
)

var rsidLookupRe = regexp.MustCompile(`(?i)^rs(\d{1,12})$`)

// RsidIndex holds the verified offline SQLite rsID lookup database metadata for a session.
type RsidIndex struct {
	Path      string
	Build     string
	Reference map[string]int64
}

func isValidRsidDatabase(canonicalPath, expectedBuild string) bool {
	db, err := openSQLiteReadOnly(canonicalPath)
	if err != nil {
		return false
	}
	defer db.Close()

	roots, err := db.tableRootPages()
	if err != nil {
		return false
	}
	metaRoot := roots["meta"]
	chromsRoot := roots["chroms"]
	rsidsRoot := roots["rsids"]
	if metaRoot == 0 || chromsRoot == 0 || rsidsRoot == 0 {
		return false
	}

	meta := make(map[string]string)
	visited := 0
	if err := db.scanBTree(metaRoot, 0, &visited, func(row sqliteRow) (bool, error) {
		if len(row.cols) >= 2 && row.cols[0].kind == sqliteText && row.cols[1].kind == sqliteText {
			meta[row.cols[0].s] = row.cols[1].s
		}
		return true, nil
	}); err != nil && !errors.Is(err, errStopScan) {
		return false
	}
	if meta["schema_version"] != "1" || meta["build"] != expectedBuild {
		return false
	}
	count, err := strconv.ParseInt(meta["count"], 10, 64)
	if err != nil || count < 1 || count > MaxSafeJSInteger {
		return false
	}

	chroms := make(map[int64]string)
	visited = 0
	if err := db.scanBTree(chromsRoot, 0, &visited, func(row sqliteRow) (bool, error) {
		if len(row.cols) >= 2 && row.cols[1].kind == sqliteText {
			cid := row.rowID
			if row.cols[0].kind == sqliteInt {
				cid = row.cols[0].i
			}
			chroms[cid] = row.cols[1].s
		}
		return true, nil
	}); err != nil && !errors.Is(err, errStopScan) {
		return false
	}
	if len(chroms) == 0 {
		return false
	}

	// Verify at least one rsids row joins to chroms (matches SELECT c.name, r.pos ... LIMIT 1).
	foundSample := false
	visited = 0
	err = db.scanBTree(rsidsRoot, 0, &visited, func(row sqliteRow) (bool, error) {
		if len(row.cols) >= 3 && row.cols[1].kind == sqliteInt && row.cols[2].kind == sqliteInt {
			if _, ok := chroms[row.cols[1].i]; ok {
				foundSample = true
				return false, nil
			}
		}
		return true, nil
	})
	if err != nil && !errors.Is(err, errStopScan) {
		return false
	}
	return foundSample
}

// InstalledRsidIndex auto-discovers and validates the installed offline dbSNP common rsID SQLite DB.
// Matches installedViewerRsidIndex in gui/app/web/src/server/viewer-rsids.ts.
func InstalledRsidIndex(
	ctx context.Context,
	fasta, referenceRoot string,
	checkOnlineOnly OnlineOnlyFunc,
) (RsidStatus, *RsidIndex, error) {
	metadata, err := ReferenceMetadata(fasta)
	if err != nil {
		return RsidStatus{}, nil, err
	}
	if metadata == nil || metadata.Build == "" {
		return RsidStatus{
			Available: false,
			FileName:  "dbsnp_common.rsid.sqlite",
			Notices:   []RsidNotice{},
		}, nil, nil
	}
	build := metadata.Build
	fileName := "dbsnp_common_" + build + ".rsid.sqlite"
	sawInvalid := false

	for _, dir := range []string{"downloads", "ref", "."} {
		candidate := filepath.Join(referenceRoot, dir, fileName)
		canonical, gerr := GuardedViewerPath(candidate, []string{referenceRoot})
		if gerr != nil {
			if IsMissingViewerPath(gerr) {
				continue
			}
			sawInvalid = true
			continue
		}
		if checkOnlineOnly != nil {
			online, oerr := checkOnlineOnly(ctx, canonical)
			if oerr != nil || online {
				continue
			}
		}
		if !isValidRsidDatabase(canonical, build) {
			sawInvalid = true
			continue
		}
		return RsidStatus{
			Available: true,
			FileName:  fileName,
			Build:     build,
			Notices:   []RsidNotice{},
		}, &RsidIndex{
			Path:      canonical,
			Build:     build,
			Reference: metadata.Reference,
		}, nil
	}

	displayBuild := build
	switch build {
	case "hg38":
		displayBuild = "GRCh38"
	case "hg19":
		displayBuild = "GRCh37"
	}
	code := "rsidMissing"
	if sawInvalid {
		code = "rsidIndexInvalid"
	}
	return RsidStatus{
		Available: false,
		FileName:  fileName,
		Build:     build,
		Notices:   []RsidNotice{{Code: code, FileName: fileName, Build: displayBuild}},
	}, nil, nil
}

// LookupRsid looks up a single rsID in the session's verified local SQLite index
// and returns a 100 bp locus window in the reference's contig naming.
// Matches lookupViewerRsid in gui/app/web/src/server/viewer-rsids.ts.
func LookupRsid(index *RsidIndex, query string, referenceRoots []string) RsidLookupResult {
	m := rsidLookupRe.FindStringSubmatch(strings.TrimSpace(query))
	if m == nil {
		return RsidLookupResult{Problem: "invalidLocus"}
	}
	numericID, err := strconv.ParseInt(m[1], 10, 64)
	if err != nil || numericID < 1 || numericID > MaxSafeJSInteger {
		return RsidLookupResult{Problem: "invalidLocus"}
	}
	if index == nil {
		return RsidLookupResult{Problem: "rsidIndexInvalid"}
	}
	canonical, err := GuardedViewerPath(index.Path, referenceRoots)
	if err != nil {
		return RsidLookupResult{Problem: "rsidIndexInvalid"}
	}

	db, err := openSQLiteReadOnly(canonical)
	if err != nil {
		return RsidLookupResult{Problem: "rsidIndexInvalid"}
	}
	defer db.Close()

	roots, err := db.tableRootPages()
	if err != nil {
		return RsidLookupResult{Problem: "rsidIndexInvalid"}
	}
	chromsRoot := roots["chroms"]
	rsidsRoot := roots["rsids"]
	if chromsRoot == 0 || rsidsRoot == 0 {
		return RsidLookupResult{Problem: "rsidIndexInvalid"}
	}

	row, err := db.lookupRowID(rsidsRoot, numericID)
	if err != nil {
		return RsidLookupResult{Problem: "rsidIndexInvalid"}
	}
	if row == nil || len(row.cols) < 3 || row.cols[1].kind != sqliteInt || row.cols[2].kind != sqliteInt {
		return RsidLookupResult{Problem: "rsidNotFound"}
	}
	cid := row.cols[1].i
	pos := row.cols[2].i

	chromRow, err := db.lookupRowID(chromsRoot, cid)
	if err != nil {
		return RsidLookupResult{Problem: "rsidIndexInvalid"}
	}
	if chromRow == nil || len(chromRow.cols) < 2 || chromRow.cols[1].kind != sqliteText {
		return RsidLookupResult{Problem: "rsidNotFound"}
	}
	chromName := chromRow.cols[1].s

	var matches []string
	for _, alias := range ContigAliases(chromName) {
		if _, ok := index.Reference[alias]; ok {
			matches = append(matches, alias)
		}
	}
	if len(matches) != 1 || matches[0] == "" {
		return RsidLookupResult{Problem: "rsidNotFound"}
	}
	chr := matches[0]
	length := index.Reference[chr]
	if length < 1 || pos < 1 || pos > length || pos > MaxSafeJSInteger {
		return RsidLookupResult{Problem: "rsidNotFound"}
	}

	start := pos - rsidHalfWindow
	if start < 1 {
		start = 1
	}
	end := start + rsidWindowBp - 1
	if end > length {
		end = length
	}
	start = end - rsidWindowBp + 1
	if start < 1 {
		start = 1
	}
	return RsidLookupResult{
		Locus: fmt.Sprintf("%s:%d-%d", chr, start, end),
		Rsid:  "rs" + m[1],
	}
}
