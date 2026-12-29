package runner

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"context"
	"encoding/binary"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/hts"
)

// ContigPresence summarizes which chromosome groups are present in a genomic file.
// Known is false when contig membership could not be determined reliably (e.g. online-only,
// unindexed non-header format, or unsupported file type); callers must not disable actions
// when Known is false.
type ContigPresence struct {
	Known        bool
	HasAutosomes bool
	HasChrY      bool
	HasChrM      bool
}

type contigCacheKey struct {
	path      string
	size      int64
	modUnixNS int64
	idxPath   string
	idxSize   int64
	idxModNS  int64
}

var (
	contigCacheMu sync.Mutex
	contigCache   = make(map[contigCacheKey]ContigPresence)
)

const (
	maxContigCacheEntries = 256
	maxIndexReadBytes     = 32 << 20 // 32 MiB cap for .bai/.crai/.tbi/.fai
	maxVCFHeaderReadBytes = 2 << 20  // 2 MiB cap for VCF ##contig scanning
)

// InspectContigPresence reports whether a genomic file contains autosomes, chrY, and/or chrM.
// It uses index files (.bai, .crai, .tbi, .fai) when available so Y-only or MT-only BAM/CRAM/VCF
// files whose headers still declare all 24 reference contigs are detected accurately.
// Never materializes online-only cloud placeholders and never runs external subprocesses.
func InspectContigPresence(ctx context.Context, resolvedPath string, isOnlineOnly OnlineOnlyCheckFunc) ContigPresence {
	if resolvedPath == "" {
		return ContigPresence{}
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	info, err := os.Stat(resolvedPath)
	if err != nil || !info.Mode().IsRegular() {
		return ContigPresence{}
	}
	if online, oerr := isOnlineOnly(ctx, resolvedPath); oerr != nil || online {
		return ContigPresence{}
	}

	idxPath := companionIndexForContigs(resolvedPath)
	var idxSize, idxMod int64
	if idxPath != "" {
		if st, serr := os.Stat(idxPath); serr == nil && st.Mode().IsRegular() {
			if online, oerr := isOnlineOnly(ctx, idxPath); oerr == nil && !online {
				idxSize = st.Size()
				idxMod = st.ModTime().UnixNano()
			} else {
				idxPath = ""
			}
		} else {
			idxPath = ""
		}
	}

	key := contigCacheKey{
		path:      resolvedPath,
		size:      info.Size(),
		modUnixNS: info.ModTime().UnixNano(),
		idxPath:   idxPath,
		idxSize:   idxSize,
		idxModNS:  idxMod,
	}
	contigCacheMu.Lock()
	if cached, ok := contigCache[key]; ok {
		contigCacheMu.Unlock()
		return cached
	}
	contigCacheMu.Unlock()

	res := sniffContigPresence(resolvedPath, idxPath)

	contigCacheMu.Lock()
	if len(contigCache) >= maxContigCacheEntries {
		clear(contigCache)
	}
	contigCache[key] = res
	contigCacheMu.Unlock()
	return res
}

func companionIndexForContigs(resolved string) string {
	lower := strings.ToLower(resolved)
	var candidates []string
	switch {
	case strings.HasSuffix(lower, ".bam"):
		noExt := strings.TrimSuffix(resolved, filepath.Ext(resolved))
		candidates = []string{resolved + ".bai", noExt + ".bai"}
	case strings.HasSuffix(lower, ".cram"):
		noExt := strings.TrimSuffix(resolved, filepath.Ext(resolved))
		candidates = []string{resolved + ".crai", noExt + ".crai"}
	case strings.HasSuffix(lower, ".vcf.gz"), strings.HasSuffix(lower, ".vcf.bgz"), strings.HasSuffix(lower, ".gvcf.gz"):
		candidates = []string{resolved + ".tbi"}
	case isConsensusOrFastaPath(lower):
		candidates = []string{resolved + ".fai"}
	}
	for _, c := range candidates {
		if isRegularFile(c) {
			return c
		}
	}
	return ""
}

func isConsensusOrFastaPath(lower string) bool {
	for _, suf := range []string{".cfa.gz", ".cfa.bgz", ".cfa", ".cfna.gz", ".cfna", ".fa.gz", ".fa.bgz", ".fa", ".fasta.gz", ".fasta", ".fna.gz", ".fna"} {
		if strings.HasSuffix(lower, suf) {
			return true
		}
	}
	return false
}

func sniffContigPresence(resolved, idxPath string) ContigPresence {
	lower := strings.ToLower(resolved)
	switch {
	case strings.HasSuffix(lower, ".bam"):
		return sniffAlignmentContigs(resolved, idxPath, true)
	case strings.HasSuffix(lower, ".cram"):
		return sniffAlignmentContigs(resolved, idxPath, false)
	case strings.HasSuffix(lower, ".sam"):
		text, complete := readSAMHeader(resolved)
		if !complete {
			return ContigPresence{}
		}
		return presenceFromContigNames(parseSAMHeaderContigNames(text))
	case variantFileKind(resolved) != "":
		if idxPath != "" && strings.HasSuffix(strings.ToLower(idxPath), ".tbi") {
			if names, ok := readTabixContigNames(idxPath); ok && len(names) > 0 {
				return presenceFromContigNames(names)
			}
		}
		if names, ok := readVCFHeaderContigNames(resolved); ok && len(names) > 0 {
			return presenceFromContigNames(names)
		}
		return ContigPresence{}
	case isConsensusOrFastaPath(lower):
		if idxPath != "" {
			if names, ok := readFAIContigNames(idxPath); ok && len(names) > 0 {
				return presenceFromContigNames(names)
			}
		}
		return ContigPresence{}
	default:
		return ContigPresence{}
	}
}

func sniffAlignmentContigs(resolved, idxPath string, isBAM bool) ContigPresence {
	info, err := hts.SniffFile(resolved)
	if err != nil || info == nil {
		return ContigPresence{}
	}
	headerNames := parseSAMHeaderContigNames(info.HeaderText)
	if len(headerNames) == 0 {
		return ContigPresence{}
	}
	if idxPath != "" {
		if isBAM {
			if active, ok := readBAMIndexActiveRefIDs(idxPath, len(headerNames)); ok {
				if len(active) == 0 {
					// Indexed BAM with zero mapped reads anywhere: don't disable on contig grounds alone.
					return ContigPresence{}
				}
				names := make([]string, 0, len(active))
				for refID := range active {
					if refID >= 0 && refID < len(headerNames) {
						names = append(names, headerNames[refID])
					}
				}
				return presenceFromContigNames(names)
			}
		} else {
			if active, ok := readCRAIActiveRefIDs(idxPath); ok {
				if len(active) == 0 {
					return ContigPresence{}
				}
				names := make([]string, 0, len(active))
				for refID := range active {
					if refID >= 0 && refID < len(headerNames) {
						names = append(names, headerNames[refID])
					}
				}
				return presenceFromContigNames(names)
			}
		}
	}
	return presenceFromContigNames(headerNames)
}

func parseSAMHeaderContigNames(headerText string) []string {
	if headerText == "" {
		return nil
	}
	var names []string
	for _, line := range strings.Split(strings.ReplaceAll(headerText, "\r\n", "\n"), "\n") {
		if !strings.HasPrefix(line, "@SQ\t") {
			continue
		}
		for _, field := range strings.Split(line, "\t")[1:] {
			if strings.HasPrefix(field, "SN:") {
				sn := strings.TrimSpace(field[3:])
				if sn != "" {
					names = append(names, sn)
				}
				break
			}
		}
	}
	return names
}

// readBAMIndexActiveRefIDs parses a standard BAI\x01 index and returns the set of
// reference IDs that have at least one mapped read (using bin 37450 metadata when present,
// or non-empty bin list otherwise).
func readBAMIndexActiveRefIDs(baiPath string, maxRefs int) (map[int]struct{}, bool) {
	var data []byte
	err := dataless.WithoutMaterialization(func() error {
		f, st, oerr := confined.OpenRegularReadOnlyNonBlocking(baiPath)
		if oerr != nil {
			return oerr
		}
		defer f.Close()
		if st.Size() > maxIndexReadBytes {
			return confined.ErrTooLarge
		}
		b, rerr := io.ReadAll(io.LimitReader(f, maxIndexReadBytes+1))
		if rerr != nil {
			return rerr
		}
		if int64(len(b)) > maxIndexReadBytes {
			return confined.ErrTooLarge
		}
		data = b
		return nil
	})
	if err != nil || len(data) < 8 || string(data[:4]) != "BAI\x01" {
		return nil, false
	}
	r := bytes.NewReader(data[4:])
	var nRef int32
	if err := binary.Read(r, binary.LittleEndian, &nRef); err != nil || nRef < 0 {
		return nil, false
	}
	if maxRefs > 0 && int(nRef) > maxRefs+64 {
		return nil, false
	}
	active := make(map[int]struct{})
	for ref := 0; ref < int(nRef); ref++ {
		var nBin int32
		if err := binary.Read(r, binary.LittleEndian, &nBin); err != nil || nBin < 0 {
			return nil, false
		}
		hasDataBin := false
		sawMetaBin := false
		metaMapped := uint64(0)
		for b := 0; b < int(nBin); b++ {
			var bin uint32
			var nChunk int32
			if err := binary.Read(r, binary.LittleEndian, &bin); err != nil {
				return nil, false
			}
			if err := binary.Read(r, binary.LittleEndian, &nChunk); err != nil || nChunk < 0 {
				return nil, false
			}
			if bin == 37450 && nChunk == 2 {
				var c0Beg, c0End, c1Beg, c1End uint64
				if err := binary.Read(r, binary.LittleEndian, &c0Beg); err != nil {
					return nil, false
				}
				if err := binary.Read(r, binary.LittleEndian, &c0End); err != nil {
					return nil, false
				}
				if err := binary.Read(r, binary.LittleEndian, &c1Beg); err != nil {
					return nil, false
				}
				if err := binary.Read(r, binary.LittleEndian, &c1End); err != nil {
					return nil, false
				}
				sawMetaBin = true
				metaMapped = c1Beg
				continue
			}
			skipBytes := int64(nChunk) * 16
			if skipBytes > int64(r.Len()) {
				return nil, false
			}
			if skipBytes > 0 {
				if _, err := r.Seek(skipBytes, io.SeekCurrent); err != nil {
					return nil, false
				}
			}
			if bin != 37450 && nChunk > 0 {
				hasDataBin = true
			}
		}
		var nIntv int32
		if err := binary.Read(r, binary.LittleEndian, &nIntv); err != nil || nIntv < 0 {
			return nil, false
		}
		if int64(nIntv)*8 > int64(r.Len()) {
			return nil, false
		}
		if nIntv > 0 {
			if _, err := r.Seek(int64(nIntv)*8, io.SeekCurrent); err != nil {
				return nil, false
			}
		}
		if sawMetaBin {
			if metaMapped > 0 {
				active[ref] = struct{}{}
			}
		} else if hasDataBin {
			active[ref] = struct{}{}
		}
	}
	return active, true
}

// readCRAIActiveRefIDs parses a gzip-compressed CRAM .crai index and returns the set of
// non-negative reference sequence IDs present in any slice.
func readCRAIActiveRefIDs(craiPath string) (map[int]struct{}, bool) {
	active := make(map[int]struct{})
	ok := false
	_ = dataless.WithoutMaterialization(func() error {
		f, st, err := confined.OpenRegularReadOnlyNonBlocking(craiPath)
		if err != nil {
			return err
		}
		defer f.Close()
		if st.Size() > maxIndexReadBytes {
			return confined.ErrTooLarge
		}
		gz, err := gzip.NewReader(io.LimitReader(f, maxIndexReadBytes))
		if err != nil {
			return err
		}
		defer gz.Close()
		lr := &io.LimitedReader{R: gz, N: maxIndexReadBytes + 1}
		scanner := bufio.NewScanner(lr)
		for scanner.Scan() {
			line := scanner.Text()
			if line == "" {
				continue
			}
			tab := strings.IndexByte(line, '\t')
			if tab <= 0 {
				continue
			}
			refID, err := strconv.Atoi(line[:tab])
			if err != nil {
				continue
			}
			if refID >= 0 {
				active[refID] = struct{}{}
			}
		}
		if scanner.Err() == nil && lr.N > 0 {
			ok = true
		}
		return nil
	})
	return active, ok
}

// readTabixContigNames parses the header of a BGZF/gzip Tabix (.tbi) index and returns
// the exact list of contig names that have indexed records in the VCF.
func readTabixContigNames(tbiPath string) ([]string, bool) {
	var names []string
	ok := false
	_ = dataless.WithoutMaterialization(func() error {
		f, st, err := confined.OpenRegularReadOnlyNonBlocking(tbiPath)
		if err != nil {
			return err
		}
		defer f.Close()
		if st.Size() > maxIndexReadBytes {
			return confined.ErrTooLarge
		}
		gz, err := gzip.NewReader(io.LimitReader(f, maxIndexReadBytes))
		if err != nil {
			return err
		}
		defer gz.Close()
		var hdr [36]byte
		if _, err := io.ReadFull(gz, hdr[:]); err != nil {
			return err
		}
		if string(hdr[:4]) != "TBI\x01" {
			return nil
		}
		lNm := int32(binary.LittleEndian.Uint32(hdr[32:36]))
		if lNm <= 0 || int64(lNm) > maxIndexReadBytes {
			return nil
		}
		buf := make([]byte, lNm)
		if _, err := io.ReadFull(gz, buf); err != nil {
			return err
		}
		for _, part := range bytes.Split(buf, []byte{0}) {
			if len(part) > 0 {
				names = append(names, string(part))
			}
		}
		ok = true
		return nil
	})
	return names, ok
}

// readFAIContigNames reads sequence names from a FASTA .fai index (first tab-delimited column).
func readFAIContigNames(faiPath string) ([]string, bool) {
	var names []string
	ok := false
	_ = dataless.WithoutMaterialization(func() error {
		f, st, err := confined.OpenRegularReadOnlyNonBlocking(faiPath)
		if err != nil {
			return err
		}
		defer f.Close()
		if st.Size() > maxIndexReadBytes {
			return confined.ErrTooLarge
		}
		scanner := bufio.NewScanner(io.LimitReader(f, maxIndexReadBytes))
		for scanner.Scan() {
			line := scanner.Text()
			if line == "" {
				continue
			}
			tab := strings.IndexByte(line, '\t')
			if tab > 0 {
				names = append(names, strings.TrimSpace(line[:tab]))
			}
		}
		if scanner.Err() == nil {
			ok = true
		}
		return nil
	})
	return names, ok
}

func readVCFHeaderContigNames(vcfPath string) ([]string, bool) {
	var names []string
	ok := false
	_ = dataless.WithoutMaterialization(func() error {
		f, _, err := confined.OpenRegularReadOnlyNonBlocking(vcfPath)
		if err != nil {
			return err
		}
		defer f.Close()
		var r io.Reader = io.LimitReader(f, maxVCFHeaderReadBytes)
		var magic [2]byte
		n, _ := io.ReadFull(f, magic[:])
		if _, err := f.Seek(0, io.SeekStart); err != nil {
			return err
		}
		if n == 2 && magic[0] == 0x1f && magic[1] == 0x8b {
			gz, gerr := gzip.NewReader(io.LimitReader(f, maxVCFHeaderReadBytes))
			if gerr != nil {
				return gerr
			}
			defer gz.Close()
			r = io.LimitReader(gz, maxVCFHeaderReadBytes)
		}
		scanner := bufio.NewScanner(r)
		scanner.Buffer(make([]byte, 0, 64*1024), 512*1024)
		headerComplete := false
		for scanner.Scan() {
			line := scanner.Text()
			if strings.HasPrefix(line, "#CHROM") || !strings.HasPrefix(line, "#") {
				headerComplete = true
				break
			}
			if !strings.HasPrefix(line, "##contig=<") {
				continue
			}
			inner := strings.TrimPrefix(line, "##contig=<")
			if end := strings.IndexByte(inner, '>'); end >= 0 {
				inner = inner[:end]
			}
			for _, part := range strings.Split(inner, ",") {
				if k, v, found := strings.Cut(part, "="); found && strings.TrimSpace(k) == "ID" {
					id := strings.TrimSpace(v)
					if id != "" {
						names = append(names, id)
					}
					break
				}
			}
		}
		ok = headerComplete && scanner.Err() == nil && len(names) > 0
		return nil
	})
	return names, ok
}

func presenceFromContigNames(names []string) ContigPresence {
	if len(names) == 0 {
		return ContigPresence{}
	}
	res := ContigPresence{Known: true}
	for _, name := range names {
		switch classifyContigGroup(name) {
		case contigAutosome:
			res.HasAutosomes = true
		case contigChrY:
			res.HasChrY = true
		case contigChrM:
			res.HasChrM = true
		}
		if res.HasAutosomes && res.HasChrY && res.HasChrM {
			break
		}
	}
	return res
}

type contigGroup int

const (
	contigOther contigGroup = iota
	contigAutosome
	contigChrY
	contigChrM
)

func classifyContigGroup(raw string) contigGroup {
	s := strings.TrimSpace(raw)
	if s == "" {
		return contigOther
	}
	upper := strings.ToUpper(s)
	// Handle RefSeq / GenBank accessions (GRCh37/GRCh38/CHM13).
	if strings.HasPrefix(upper, "NC_012920") || strings.HasPrefix(upper, "J01415") || strings.HasPrefix(upper, "CP068254") || upper == "RCRS" || upper == "CRS" {
		return contigChrM
	}
	if strings.HasPrefix(upper, "NC_000024") || strings.HasPrefix(upper, "NC_060948") || strings.HasPrefix(upper, "CM000686") || strings.HasPrefix(upper, "CP086569") {
		return contigChrY
	}
	if strings.HasPrefix(upper, "CM0006") && len(upper) >= 8 {
		if n, err := strconv.Atoi(upper[6:8]); err == nil && n >= 63 && n <= 84 {
			return contigAutosome
		}
	}
	if strings.HasPrefix(upper, "NC_0000") && len(upper) >= 9 {
		if n, err := strconv.Atoi(upper[7:9]); err == nil && n >= 1 && n <= 22 {
			return contigAutosome
		}
	}
	if strings.HasPrefix(upper, "NC_0609") && len(upper) >= 9 {
		if n, err := strconv.Atoi(upper[7:9]); err == nil && n >= 25 && n <= 46 {
			return contigAutosome
		}
	}

	if strings.HasPrefix(upper, "CHR") {
		upper = upper[3:]
	}
	switch upper {
	case "M", "MT", "26":
		return contigChrM
	case "Y", "24":
		return contigChrY
	}
	if n, err := strconv.Atoi(upper); err == nil && n >= 1 && n <= 22 {
		return contigAutosome
	}
	return contigOther
}
