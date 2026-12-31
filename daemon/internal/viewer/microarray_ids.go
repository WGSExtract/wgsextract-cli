package viewer

import (
	"bufio"
	"compress/gzip"
	"crypto/sha256"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

var (
	// Matches microarray vendor marker IDs: 23andMe iXXXX, GSA-..., ilmnseq_..., vg..., exm..., etc.
	vendorMarkerRe = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9_.:-]{1,63}$`)
	plainRsIDRe    = regexp.MustCompile(`(?i)^rs\d+$`)
)

type microarrayHit struct {
	chrom string
	pos   int64
}

type cachedVendorIndex struct {
	digest [sha256.Size]byte
	// Non-rsID vendor markers (~126k entries, < 8 MB RAM) cached for O(1) lookup.
	nonRs map[string]microarrayHit
}

var (
	vendorCacheMu sync.Mutex
	vendorCache   = map[string]*cachedVendorIndex{}
)

func microarrayAllSitesFileName(build string) string {
	switch strings.ToLower(strings.TrimSpace(build)) {
	case "hg19", "grch37", "b37":
		return "All_SNPs_GRCh37_chr.tab.gz"
	case "hg38", "grch38", "b38":
		return "All_SNPs_GRCh38_chr.tab.gz"
	case "t2t", "chm13", "chm13v2", "chm13v2.0":
		return "All_SNPs_CHM13v2_chr.tab.gz"
	default:
		return ""
	}
}

func findMicroarrayAllSitesPath(build string, referenceRoots []string) string {
	name := microarrayAllSitesFileName(build)
	if name == "" {
		return ""
	}
	for _, root := range referenceRoots {
		if root == "" {
			continue
		}
		candidate := filepath.Join(root, "microarray", "all_sites", name)
		if st, err := os.Stat(candidate); err == nil && st.Mode().IsRegular() {
			return candidate
		}
	}
	return ""
}

func loadVendorNonRsCache(path string) (*cachedVendorIndex, error) {
	var entry *cachedVendorIndex
	err := withMicroarrayTable(path, func(f *os.File, meta confined.FileMeta) error {
		var err error
		entry, err = loadVendorNonRsHandle(path, f, meta)
		return err
	})
	if err != nil {
		return nil, err
	}
	return entry, nil
}

// withMicroarrayTable keeps both the open and all data reads inside the
// no-materialization scope, and refuses online-only files before any data read.
func withMicroarrayTable(path string, read func(*os.File, confined.FileMeta) error) error {
	return dataless.WithoutMaterialization(func() error {
		// Resolve the installed table's aliases once, then confine every open to
		// that canonical path. Metadata and hashes describe this same handle.
		canonical, err := filepath.EvalSymlinks(path)
		if err != nil {
			return err
		}
		canonical, err = filepath.Abs(canonical)
		if err != nil {
			return err
		}
		f, meta, err := confined.OpenRegularInDirNoFollow(filepath.Dir(canonical), filepath.Base(canonical), true)
		if err != nil {
			return err
		}
		defer f.Close()
		return read(f, meta)
	})
}

// loadVendorNonRsHandle only reads an already verified, resident table handle.
func loadVendorNonRsHandle(path string, f *os.File, meta confined.FileMeta) (*cachedVendorIndex, error) {
	entry, err := readVendorNonRsEntry(path, f, meta.Size)
	if err != nil {
		return nil, err
	}
	if err := validateMicroarrayHandle(f, meta); err != nil {
		return nil, err
	}
	vendorCacheMu.Lock()
	vendorCache[path] = entry
	vendorCacheMu.Unlock()
	return entry, nil
}

// readVendorNonRsEntry verifies the bytes before the caller checks the handle
// stamp and publishes the entry. Both passes cover the same compressed range.
func readVendorNonRsEntry(path string, f io.ReaderAt, size int64) (*cachedVendorIndex, error) {
	var entry *cachedVendorIndex
	h := sha256.New()
	if _, err := io.CopyN(h, io.NewSectionReader(f, 0, size), size); err != nil {
		return nil, err
	}
	var digest [sha256.Size]byte
	copy(digest[:], h.Sum(nil))
	vendorCacheMu.Lock()
	cur := vendorCache[path]
	vendorCacheMu.Unlock()
	if cur != nil && cur.digest == digest {
		entry = cur
	} else {
		// Hash the compressed bytes consumed by the parser too: a same-stamp
		// edit between these passes must not publish a map under the first hash.
		h.Reset()
		raw := io.TeeReader(io.NewSectionReader(f, 0, size), h)
		nonRs, err := readVendorNonRsIndex(raw)
		if err != nil {
			return nil, err
		}
		if _, err := io.Copy(io.Discard, raw); err != nil {
			return nil, err
		}
		var parsedDigest [sha256.Size]byte
		copy(parsedDigest[:], h.Sum(nil))
		if parsedDigest != digest {
			return nil, confined.ErrFileBusy
		}
		entry = &cachedVendorIndex{digest: digest, nonRs: nonRs}
	}
	return entry, nil
}

func readVendorNonRsIndex(raw io.Reader) (map[string]microarrayHit, error) {
	gz, err := gzip.NewReader(raw)
	if err != nil {
		return nil, err
	}
	defer gz.Close()
	nonRs := make(map[string]microarrayHit, 140000)
	scanner := bufio.NewScanner(gz)
	scanner.Buffer(make([]byte, 64*1024), 1024*1024)
	for scanner.Scan() {
		line := scanner.Text()
		if line == "" || line[0] == '#' {
			continue
		}
		c1 := strings.IndexByte(line, '\t')
		if c1 <= 0 {
			continue
		}
		c2 := strings.IndexByte(line[c1+1:], '\t')
		if c2 <= 0 {
			continue
		}
		id := strings.TrimSpace(line[c1+1+c2+1:])
		if id == "" || plainRsIDRe.MatchString(id) {
			continue
		}
		pos, err := strconv.ParseInt(line[c1+1:c1+1+c2], 10, 64)
		if err != nil || pos < 1 {
			continue
		}
		key := strings.ToLower(id)
		if _, exists := nonRs[key]; !exists {
			nonRs[key] = microarrayHit{chrom: line[:c1], pos: pos}
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}
	return nonRs, nil
}

func scanMicroarrayRsID(path, targetLower string) (microarrayHit, bool, error) {
	var hit microarrayHit
	var found bool
	err := withMicroarrayTable(path, func(f *os.File, meta confined.FileMeta) error {
		var err error
		hit, found, err = scanMicroarrayRsIDHandle(f, meta, targetLower)
		return err
	})
	if err != nil {
		return microarrayHit{}, false, err
	}
	return hit, found, nil
}

func scanMicroarrayRsIDHandle(f *os.File, meta confined.FileMeta, targetLower string) (microarrayHit, bool, error) {
	hit, found, err := readMicroarrayRsID(f, targetLower)
	if err != nil {
		return microarrayHit{}, false, err
	}
	if err := validateMicroarrayHandle(f, meta); err != nil {
		return microarrayHit{}, false, err
	}
	return hit, found, nil
}

// Both table readers must verify the same handle stamp before publishing a result.
func validateMicroarrayHandle(f *os.File, meta confined.FileMeta) error {
	after, err := confined.FileHandleMeta(f)
	if err != nil {
		return err
	}
	if !meta.SameObject(after) || meta.Size != after.Size || meta.MtimeNs != after.MtimeNs || meta.CtimeNs != after.CtimeNs || after.IsOnlineOnly {
		return confined.ErrFileBusy
	}
	return nil
}

func readMicroarrayRsID(raw io.Reader, targetLower string) (microarrayHit, bool, error) {
	gz, err := gzip.NewReader(raw)
	if err != nil {
		return microarrayHit{}, false, err
	}
	defer gz.Close()

	scanner := bufio.NewScanner(gz)
	scanner.Buffer(make([]byte, 64*1024), 1024*1024)
	for scanner.Scan() {
		line := scanner.Text()
		if line == "" || line[0] == '#' {
			continue
		}
		c1 := strings.IndexByte(line, '\t')
		if c1 <= 0 {
			continue
		}
		c2 := strings.IndexByte(line[c1+1:], '\t')
		if c2 < 0 {
			continue
		}
		id := strings.TrimSpace(line[c1+1+c2+1:])
		if !strings.EqualFold(id, targetLower) {
			continue
		}
		pos, err := strconv.ParseInt(line[c1+1:c1+1+c2], 10, 64)
		if err != nil || pos < 1 {
			return microarrayHit{}, false, fmt.Errorf("invalid position for microarray rsID %q", id)
		}
		// Scan can yield a buffered match after gzip has already reported an error.
		// Preserve early exit; unread table data is not validated.
		if err := scanner.Err(); err != nil {
			return microarrayHit{}, false, err
		}
		return microarrayHit{chrom: line[:c1], pos: pos}, true, nil
	}
	return microarrayHit{}, false, scanner.Err()
}

// LookupMicroarrayID resolves a microarray vendor marker ID (23andMe iXXXX, GSA-...,
// ilmnseq_..., vg..., or any rare rsID present on microarray chips) using the installed
// All_SNPs_<build>_chr.tab.gz table.
func LookupMicroarrayID(build string, reference map[string]int64, query string, referenceRoots []string) RsidLookupResult {
	trimmed := strings.TrimSpace(query)
	if !vendorMarkerRe.MatchString(trimmed) {
		return RsidLookupResult{Problem: "invalidLocus"}
	}
	allSites := findMicroarrayAllSitesPath(build, referenceRoots)
	if allSites == "" {
		return RsidLookupResult{Problem: "rsidNotFound"}
	}
	var (
		hit   microarrayHit
		found bool
	)
	lower := strings.ToLower(trimmed)
	if plainRsIDRe.MatchString(trimmed) {
		var err error
		hit, found, err = scanMicroarrayRsID(allSites, lower)
		if err != nil {
			return RsidLookupResult{Problem: "rsidSearchUnavailable"}
		}
	} else {
		cache, err := loadVendorNonRsCache(allSites)
		if err != nil {
			return RsidLookupResult{Problem: "rsidSearchUnavailable"}
		}
		hit, found = cache.nonRs[lower]
	}
	if !found {
		return RsidLookupResult{Problem: "rsidNotFound"}
	}
	var matches []string
	for _, alias := range ContigAliases(hit.chrom) {
		if _, ok := reference[alias]; ok {
			matches = append(matches, alias)
		}
	}
	if len(matches) != 1 || matches[0] == "" {
		return RsidLookupResult{Problem: "rsidNotFound"}
	}
	chr := matches[0]
	contigLen := reference[chr]
	if hit.pos < 1 || hit.pos > contigLen {
		return RsidLookupResult{Problem: "rsidNotFound"}
	}
	start := hit.pos - 50
	if start < 1 {
		start = 1
	}
	end := hit.pos + 50
	if end > contigLen {
		end = contigLen
	}
	return RsidLookupResult{
		Locus: fmt.Sprintf("%s:%d-%d", chr, start, end),
		Rsid:  trimmed,
	}
}
