package viewer

import (
	"bufio"
	"compress/gzip"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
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
	path  string
	size  int64
	mtime int64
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
	st, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	size := st.Size()
	mtime := st.ModTime().UnixNano()

	vendorCacheMu.Lock()
	if cur := vendorCache[path]; cur != nil && cur.size == size && cur.mtime == mtime {
		vendorCacheMu.Unlock()
		return cur, nil
	}
	vendorCacheMu.Unlock()

	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer func() { _ = f.Close() }()
	gz, err := gzip.NewReader(f)
	if err != nil {
		return nil, err
	}
	defer func() { _ = gz.Close() }()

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
	entry := &cachedVendorIndex{path: path, size: size, mtime: mtime, nonRs: nonRs}
	vendorCacheMu.Lock()
	vendorCache[path] = entry
	vendorCacheMu.Unlock()
	return entry, nil
}

func scanMicroarrayRsID(path, targetLower string) (microarrayHit, bool) {
	f, err := os.Open(path)
	if err != nil {
		return microarrayHit{}, false
	}
	defer func() { _ = f.Close() }()
	gz, err := gzip.NewReader(f)
	if err != nil {
		return microarrayHit{}, false
	}
	defer func() { _ = gz.Close() }()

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
		if !strings.EqualFold(id, targetLower) {
			continue
		}
		pos, err := strconv.ParseInt(line[c1+1:c1+1+c2], 10, 64)
		if err != nil || pos < 1 {
			return microarrayHit{}, false
		}
		return microarrayHit{chrom: line[:c1], pos: pos}, true
	}
	return microarrayHit{}, false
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
		hit, found = scanMicroarrayRsID(allSites, lower)
	} else {
		cache, err := loadVendorNonRsCache(allSites)
		if err != nil {
			return RsidLookupResult{Problem: "rsidNotFound"}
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
