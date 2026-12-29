package viewer

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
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
	rootID    dirIdentity
	hasRootID bool
}

func isValidRsidDatabase(canonicalPath, expectedBuild string) bool {
	db, err := openSQLiteReadOnly(canonicalPath)
	if err != nil {
		return false
	}
	defer db.Close()
	return validateRsidDB(db, expectedBuild, newSQLiteBudget())
}

func isValidRsidDatabaseFromHandle(f *os.File, meta confined.FileMeta, expectedBuild string) bool {
	db, err := openSQLiteFromHandle(f, meta)
	if err != nil {
		return false
	}
	// Do not close f via db.Close() because the caller owns vf.Close().
	return validateRsidDB(db, expectedBuild, newSQLiteBudget())
}

func validateRsidDB(db *sqliteDB, expectedBuild string, budget *sqliteBudget) bool {
	roots, err := db.tableRootPages(budget)
	if err != nil {
		return false
	}
	metaRoot := roots["meta"]
	chromsRoot := roots["chroms"]
	rsidsRoot := roots["rsids"]
	if metaRoot == 0 || chromsRoot == 0 || rsidsRoot == 0 {
		return false
	}

	var (
		schemaVersion string
		buildVal      string
		countVal      string
		invalidMeta   bool
	)
	if err := db.scanBTree(metaRoot, 0, budget, 2, func(row sqliteRow) (bool, error) {
		if len(row.cols) >= 2 && row.cols[0].kind == sqliteText && row.cols[1].kind == sqliteText {
			switch row.cols[0].s {
			case "schema_version":
				if len(row.cols[1].s) > maxSQLiteMetaValLen {
					invalidMeta = true
					return false, nil
				}
				schemaVersion = row.cols[1].s
			case "build":
				if len(row.cols[1].s) > maxSQLiteMetaValLen {
					invalidMeta = true
					return false, nil
				}
				buildVal = row.cols[1].s
			case "count":
				if len(row.cols[1].s) > maxSQLiteMetaValLen {
					invalidMeta = true
					return false, nil
				}
				countVal = row.cols[1].s
			}
		}
		return true, nil
	}); err != nil && !errors.Is(err, errStopScan) {
		return false
	}
	if invalidMeta || schemaVersion != "1" || buildVal != expectedBuild {
		return false
	}
	count, err := strconv.ParseInt(countVal, 10, 64)
	if err != nil || count < 1 || count > MaxSafeJSInteger {
		return false
	}

	chromIDs := make(map[int64]struct{})
	if err := db.scanBTree(chromsRoot, 0, budget, 2, func(row sqliteRow) (bool, error) {
		if len(row.cols) >= 2 && row.cols[1].kind == sqliteText {
			if len(row.cols[1].s) == 0 || len(row.cols[1].s) > maxSQLiteChromNameLen {
				return false, errors.New("invalid sqlite chrom name")
			}
			cid := row.rowID
			if row.cols[0].kind == sqliteInt {
				cid = row.cols[0].i
			}
			if _, exists := chromIDs[cid]; !exists {
				if len(chromIDs) >= maxSQLiteChromEntries {
					return false, errors.New("too many sqlite chroms")
				}
				chromIDs[cid] = struct{}{}
			}
		}
		return true, nil
	}); err != nil && !errors.Is(err, errStopScan) {
		return false
	}
	if len(chromIDs) == 0 {
		return false
	}

	// Verify at least one rsids row joins to chroms (matches SELECT c.name, r.pos ... LIMIT 1).
	foundSample := false
	err = db.scanBTree(rsidsRoot, 0, budget, 3, func(row sqliteRow) (bool, error) {
		if len(row.cols) >= 3 && row.cols[1].kind == sqliteInt && row.cols[2].kind == sqliteInt {
			if _, ok := chromIDs[row.cols[1].i]; ok {
				sample, err := db.lookupRowID(rsidsRoot, row.rowID, budget, 3)
				if err != nil {
					return false, err
				}
				chrom, err := db.lookupRowID(chromsRoot, row.cols[1].i, budget, 2)
				if err != nil {
					return false, err
				}
				foundSample = sample != nil && len(sample.cols) >= 3 && chrom != nil && len(chrom.cols) >= 2 && chrom.cols[1].kind == sqliteText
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
func InstalledRsidIndex(
	ctx context.Context,
	fasta, referenceRoot string,
	checkOnlineOnly OnlineOnlyFunc,
) (RsidStatus, *RsidIndex, error) {
	metadata, err := ReferenceMetadata(fasta)
	if err != nil {
		return RsidStatus{}, nil, err
	}
	return installedRsidIndexWithMetadata(ctx, metadata, referenceRoot, checkOnlineOnly)
}

func installedRsidIndexWithMetadata(
	ctx context.Context,
	metadata *RefMetadata,
	referenceRoot string,
	checkOnlineOnly OnlineOnlyFunc,
) (RsidStatus, *RsidIndex, error) {
	build := ""
	if metadata != nil {
		build = annotationBuild(metadata.Reference, metadata.Build)
	}
	if build == "" {
		return RsidStatus{
			Available: false,
			FileName:  "dbsnp_common.rsid.sqlite",
			Notices:   []RsidNotice{},
		}, nil, nil
	}
	fileName := "dbsnp_common_" + build + ".rsid.sqlite"
	sawInvalid := false

	for _, dir := range []string{"downloads", "ref", "."} {
		candidate := filepath.Join(referenceRoot, dir, fileName)
		vf, gerr := openGuardedViewerFile(ctx, candidate, []string{referenceRoot}, false, false, checkOnlineOnly, nil)
		if gerr != nil {
			if errors.Is(gerr, confined.ErrOnlineOnly) || IsMissingViewerPath(gerr) {
				continue
			}
			sawInvalid = true
			continue
		}
		valid := isValidRsidDatabaseFromHandle(vf.file, vf.meta, build)
		canonical := vf.canonical
		rootID := vf.rootID
		hasRootID := vf.hasRootID
		_ = vf.Close()
		if !valid {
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
			rootID:    rootID,
			hasRootID: hasRootID,
		}, nil
	}

	displayBuild := build
	switch build {
	case "hg38":
		displayBuild = "GRCh38"
	case "hg19":
		displayBuild = "GRCh37"
	case "t2t":
		displayBuild = "T2T-CHM13"
	}
	code := "rsidMissing"
	if sawInvalid {
		code = "rsidIndexInvalid"
	}
	var fallbackIndex *RsidIndex
	if findMicroarrayAllSitesPath(build, []string{referenceRoot}) != "" {
		fallbackIndex = &RsidIndex{
			Build:     build,
			Reference: metadata.Reference,
		}
	}
	return RsidStatus{
		Available: false,
		FileName:  fileName,
		Build:     build,
		Notices:   []RsidNotice{{Code: code, FileName: fileName, Build: displayBuild}},
	}, fallbackIndex, nil
}

// LookupRsid looks up a single rsID (in the verified local dbSNP SQLite index, falling back
// to microarray vendor all_sites tables) or a microarray vendor marker ID (such as 23andMe
// iXXXX, GSA-..., ilmnseq_..., etc.) and returns a 100 bp locus window.
func LookupRsid(index *RsidIndex, query string, referenceRoots []string) RsidLookupResult {
	trimmed := strings.TrimSpace(query)
	m := rsidLookupRe.FindStringSubmatch(trimmed)
	if m == nil {
		if index != nil && vendorMarkerRe.MatchString(trimmed) && strings.ContainsAny(trimmed, "0123456789_.:-") {
			res := LookupMicroarrayID(index.Build, index.Reference, trimmed, referenceRoots)
			if res.Problem == "" || findMicroarrayAllSitesPath(index.Build, referenceRoots) != "" {
				return res
			}
		}
		return RsidLookupResult{Problem: "invalidLocus"}
	}
	numericID, err := strconv.ParseInt(m[1], 10, 64)
	if err != nil || numericID < 1 || numericID > MaxSafeJSInteger {
		return RsidLookupResult{Problem: "invalidLocus"}
	}
	if index == nil {
		return RsidLookupResult{Problem: "rsidIndexInvalid"}
	}
	if index.Path == "" {
		return LookupMicroarrayID(index.Build, index.Reference, trimmed, referenceRoots)
	}
	var expectedRoot *dirIdentity
	if index.hasRootID {
		idCopy := index.rootID
		expectedRoot = &idCopy
	}
	vf, err := openGuardedViewerFile(context.Background(), index.Path, referenceRoots, false, false, nil, expectedRoot)
	if err != nil {
		return RsidLookupResult{Problem: "rsidIndexInvalid"}
	}
	defer vf.Close()

	db, err := openSQLiteFromHandle(vf.file, vf.meta)
	if err != nil {
		return RsidLookupResult{Problem: "rsidIndexInvalid"}
	}

	budget := newSQLiteBudget()
	roots, err := db.tableRootPages(budget)
	if err != nil {
		return RsidLookupResult{Problem: "rsidIndexInvalid"}
	}
	chromsRoot := roots["chroms"]
	rsidsRoot := roots["rsids"]
	if chromsRoot == 0 || rsidsRoot == 0 {
		return RsidLookupResult{Problem: "rsidIndexInvalid"}
	}

	row, err := db.lookupRowID(rsidsRoot, numericID, budget, 3)
	if err != nil {
		return RsidLookupResult{Problem: "rsidIndexInvalid"}
	}
	if row == nil || len(row.cols) < 3 || row.cols[1].kind != sqliteInt || row.cols[2].kind != sqliteInt {
		if micro := LookupMicroarrayID(index.Build, index.Reference, trimmed, referenceRoots); micro.Problem == "" {
			return micro
		}
		return RsidLookupResult{Problem: "rsidNotFound"}
	}
	cid := row.cols[1].i
	pos := row.cols[2].i

	chromRow, err := db.lookupRowID(chromsRoot, cid, budget, 2)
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
