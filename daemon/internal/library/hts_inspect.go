package library

import (
	"bufio"
	"bytes"
	"compress/flate"
	"compress/gzip"
	"crypto/md5"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/hts"
)

const (
	alignmentHeaderLimit int64 = 2 << 20   // 2 MiB bound for BAM/CRAM header reads
	vcfHeaderLimit       int64 = 256 << 10 // 256 KiB bound for VCF header reads
	rawHeaderLimit       int64 = 4096      // 4 KiB head sniff for microarray files
	cfastaHeaderLimit    int64 = 8192      // 8 KiB head peek for .cfa files
)

type suffixKindRule struct {
	kind     FileKind
	suffixes []string
}

// Exact suffix precedence matching _SUFFIXES in src/wgsextract_cli/server/library.py.
var suffixKindRules = []suffixKindRule{
	{KindBAM, []string{".bam"}},
	{KindCRAM, []string{".cram"}},
	{KindGVCF, []string{".g.vcf", ".g.vcf.gz", ".g.vcf.bgz", ".gvcf", ".gvcf.gz", ".gvcf.bgz"}},
	{KindVCF, []string{".vcf", ".vcf.gz", ".vcf.bgz"}},
	{KindFASTQ, []string{".fastq", ".fq", ".fastq.gz", ".fq.gz", ".fastq.bgz", ".fq.bgz"}},
	{KindRAW, []string{".raw", ".raw.gz"}},
	{KindCFASTA, []string{".cfa", ".cfa.gz", ".cfa.bgz", ".bfa", ".bfa.gz", ".bfa.bgz"}},
	{KindHFASTA, []string{".hfna", ".hfna.gz", ".hfna.bgz"}},
}

var (
	rawZipPrefixes = []string{
		"genome_",
		"23andme",
		"ancestrydna",
		"myheritage",
		"ftdna",
		"livingdna",
	}

	chr1LengthBuilds = map[int64]string{
		247249719: "hg18",
		249250621: "hg19",
		248956422: "hg38",
		248387328: "t2t",
	}

	// Authoritative chrY lengths matching core/builds.py:CHRY_LENGTH_BUILDS.
	chrYLengthBuilds = map[int64]string{
		57772954: "hg18",
		59373566: "hg19",
		57227415: "hg38",
		62460029: "t2t",
	}

	// Build-name tokens matching core/builds.py BUILD_PATH_TOKENS.
	buildPathRules = []struct {
		build string
		re    *regexp.Regexp
	}{
		{"hg38", regexp.MustCompile(`(?i)(?:^|[^a-z0-9])(?:hg38|grch38|hs38dh|hs38d1v0|hs38d1[astcv]?|hs38a|hs38)(?:p[0-9]+)?(?:$|[^a-z0-9])`)},
		{"hg19", regexp.MustCompile(`(?i)(?:^|[^a-z0-9])(?:hg19|hg37|grch37|hs37d5|hs37)(?:p[0-9]+)?(?:$|[^a-z0-9])`)},
		{"hg18", regexp.MustCompile(`(?i)(?:^|[^a-z0-9])(?:hg18|ncbi\s*36|build[\s_-]*36)(?:p[0-9]+)?(?:$|[^a-z0-9])`)},
		{"t2t", regexp.MustCompile(`(?i)(?:^|[^a-z0-9])(?:t2tv20[ua]?|t2tv2(?:\.0)?|t2tv1[01]|t2tv09|t2t|chm13v2(?:\.0)?|chm13v11?y|chm13)(?:p[0-9]+)?(?:$|[^a-z0-9])`)},
	}

	rawVendorCues = []struct {
		name string
		re   *regexp.Regexp
	}{
		{"23andMe", regexp.MustCompile(`(?i)23andMe`)},
		{"AncestryDNA", regexp.MustCompile(`(?i)AncestryDNA`)},
		{"MyHeritage", regexp.MustCompile(`(?i)MyHeritage`)},
		{"Living DNA", regexp.MustCompile(`(?i)Living\s?DNA`)},
		{"FamilyTreeDNA", regexp.MustCompile(`(?i)Family\s?Tree\s?DNA|FTDNA`)},
		{"SelfDecode", regexp.MustCompile(`(?i)SelfDecode`)},
	}

	rawBuildCues = []struct {
		build string
		re    *regexp.Regexp
	}{
		{"NCBI36", regexp.MustCompile(`(?i)\bbuild\s*36\b|\bNCBI\s*36\b|\bhg18\b`)},
		{"GRCh37", regexp.MustCompile(`(?i)\bbuild\s*37\b|\bGRCh\s*37\b|\bhg19\b`)},
		{"GRCh38", regexp.MustCompile(`(?i)\bbuild\s*38\b|\bGRCh\s*38\b|\bhg38\b`)},
		{"CHM13", regexp.MustCompile(`(?i)\bT2T[-\s]*CHM13(?:v[\d.]+)?\b|\bCHM13(?:v[\d.]+)?\b|\bhs1\b`)},
	}

	rawChipCues = []*regexp.Regexp{
		regexp.MustCompile(`(?i)array version:?\s*([A-Za-z0-9._-]+)`),
		regexp.MustCompile(`(?i)##chip=\s*([A-Za-z0-9._-]+)`),
	}

	deepVariantSourceRe  = regexp.MustCompile(`(?im)^##source="?DeepVariant(?:["\s-]|$)`)
	deepVariantVersionRe = regexp.MustCompile(`(?im)^##DeepVariant_version="?v?([0-9]{1,4}(?:\.[0-9]{1,4}){0,3})"?\s*$`)
	cfastaModifierRe     = regexp.MustCompile(`\[([^=\]]+)=([^\]]*)\]`)

	callerNames = map[string]string{
		"deepvariant": "DeepVariant",
		"mutect2":     "Mutect2",
		"dragen":      "DRAGEN",
		"clair3":      "Clair3",
		"gatk":        "GATK",
		"freebayes":   "FreeBayes",
		"strelka":     "Strelka",
		"bcftools":    "bcftools",
	}
)

// inspectedFile holds the header-sniffed metadata for a single file (safe to cache by path+stamp).
type inspectedFile struct {
	Kind               FileKind
	Build              string
	Ref                string
	RefSignature       string
	Caller             string
	Kit                string
	CoordinateSorted   *bool
	Indexable          bool
	PlainVCF           bool
	PlainVCFHeader     bool
	BGZFEOFMissing     bool
	GzipCopyState      gzipCopyState
	VCFOrderProblem    string
	VariantHeader      *VariantHeader
	HasContigs         bool
	AlignmentTrailerOK bool
	Unaligned          bool
	FastqUncompressed  bool
	VariantProblem     string
	RetryInspection    bool
	HeaderOnlySkipped  bool
	OnlineOnly         bool
}

// ClassifyBySuffix determines the FileKind from filename alone without opening the file.
// Returns (kind, needsContentCheck).
// Matches _kind(..., allow_read=False) in library.py when online_only is true.
func ClassifyBySuffix(name string) (kind FileKind, needsContent bool) {
	lower := strings.ToLower(name)
	for _, rule := range suffixKindRules {
		for _, suffix := range rule.suffixes {
			if strings.HasSuffix(lower, suffix) {
				return rule.kind, false
			}
		}
	}
	if strings.HasSuffix(lower, ".txt.gz") ||
		strings.HasSuffix(lower, ".csv.gz") ||
		strings.HasSuffix(lower, ".tsv.gz") ||
		strings.HasSuffix(lower, ".txt") ||
		strings.HasSuffix(lower, ".csv") ||
		strings.HasSuffix(lower, ".tsv") ||
		strings.HasSuffix(lower, ".zip") {
		return KindUnknown, true
	}
	return "", false
}

// inspectOpenFile inspects a regular file in parentFD without following symlinks and without
// materializing dataless files. Caller must already have verified !onlineOnly.
func inspectChildFile(parentFD *os.File, parentName, name string, meta confined.FileMeta, suffixKind FileKind, needsContent bool) (inspectedFile, error) {
	var result inspectedFile
	var openErr error

	// Fast path for vendor-named .zip microarray downloads: name-only check matches library.py.
	// Other .zip files (such as WGS Extract's zipped vendor kits) fall through to bounded
	// local-header inspection without materializing dataless files or reading the central directory.
	lower := strings.ToLower(name)
	if needsContent && strings.HasSuffix(lower, ".zip") {
		for _, prefix := range rawZipPrefixes {
			if strings.HasPrefix(lower, prefix) {
				return inspectedFile{Kind: KindRAW, Indexable: false}, nil
			}
		}
	}

	err := dataless.WithoutMaterialization(func() error {
		f, err := confined.OpenChildFileNoFollow(parentFD, name, false)
		if err != nil {
			openErr = err
			return err
		}
		defer f.Close()

		fmeta, err := confined.FileHandleMeta(f)
		if err != nil {
			openErr = err
			return err
		}
		if !fmeta.IsRegular {
			openErr = confined.ErrNotRegular
			return confined.ErrNotRegular
		}
		if fmeta.IsOnlineOnly {
			result = inspectedFile{Kind: onlineOnlyKind(suffixKind, needsContent), OnlineOnly: true}
			return nil
		}

		if needsContent {
			result, err = inspectMicroarrayCandidate(f, parentName, name, fmeta.Size)
			return err
		}

		switch suffixKind {
		case KindBAM, KindCRAM:
			result = inspectAlignment(f, suffixKind, fmeta.Size)
		case KindVCF, KindGVCF:
			result = inspectVCF(f, suffixKind, lower, fmeta.Size)
		case KindFASTQ:
			result = inspectFASTQ(f)
		case KindCFASTA, KindHFASTA:
			result = inspectConsensusFASTA(f, suffixKind, lower)
		case KindRAW:
			result = inspectRawFile(f, parentName, name, fmeta.Size)
		default:
			result = inspectedFile{Kind: suffixKind}
		}
		return nil
	})
	if err != nil {
		if isDatalessReadRefused(err) || isDatalessReadRefused(openErr) {
			return inspectedFile{
				Kind:       onlineOnlyKind(suffixKind, needsContent),
				OnlineOnly: true,
			}, nil
		}
		return inspectedFile{}, err
	}
	return result, nil
}

func onlineOnlyKind(suffixKind FileKind, needsContent bool) FileKind {
	if needsContent {
		return KindUnknown
	}
	return suffixKind
}

func inspectAlignment(f *os.File, kind FileKind, size int64) inspectedFile {
	res := inspectedFile{Kind: kind, Indexable: true}
	info, err := hts.SniffReader(f, alignmentHeaderLimit)
	if err != nil {
		if isDatalessReadRefused(err) {
			res.OnlineOnly = true
		}
		return res
	}
	if info.Format == hts.FormatBAM {
		res.Kind = KindBAM
	} else if info.Format == hts.FormatCRAM {
		res.Kind = KindCRAM
	}
	if sorted, ok := alignmentSortOrder(info.HeaderText); ok {
		res.CoordinateSorted = &sorted
	}
	res.AlignmentTrailerOK = checkAlignmentTrailerOK(f, res.Kind, size)
	if len(info.Contigs) == 0 {
		res.Unaligned = true
		return res
	}
	res.HasContigs = true
	res.Build = BuildFromChr1Length(info.Contigs)
	res.RefSignature = SequenceSignature(info.Contigs, info.HeaderText)
	return res
}

func inspectVCF(f io.ReadSeeker, kind FileKind, lowerName string, size int64) inspectedFile {
	res := inspectedFile{Kind: kind}
	probe := probeVCFHeaderHandle(f, size)
	res.RetryInspection = probe.RetryInspection
	if probe.OnlineOnly {
		res.OnlineOnly = true
		return res
	}
	if probe.Problem != "" || probe.HeaderText == "" {
		res.Indexable = false
		res.VariantProblem = probe.Problem
		return res
	}
	res.Indexable = probe.BGZF
	res.PlainVCFHeader = probe.Plain
	res.PlainVCF = probe.Plain && strings.HasSuffix(lowerName, ".vcf")
	contigs := parseVCFContigLengths(probe.HeaderText)
	if len(contigs) > 0 {
		res.HasContigs = true
		res.Build = BuildFromChr1Length(contigs)
		res.RefSignature = SequenceSignature(contigs, probe.HeaderText)
	}
	if res.Build == "" {
		res.Build = buildFromVCFHeader(probe.HeaderText)
	}
	res.Caller = detectVCFCaller(probe.HeaderText)
	res.VariantHeader = parseVariantHeader(probe.HeaderText)

	if res.Indexable {
		missing, online, verified := checkBGZFEOFMissing(f, size)
		if online {
			res.RetryInspection = true
			res.OnlineOnly = true
			return res
		}
		if !verified {
			res.Indexable = false
			res.RetryInspection = true
			res.VariantProblem = "The VCF trailer could not be read."
			return res
		}
		res.BGZFEOFMissing = missing
	} else {
		if !res.PlainVCFHeader {
			state, online, completed := checkGzipCopyHandle(f, size)
			res.RetryInspection = !completed
			if online {
				res.OnlineOnly = true
				return res
			}
			res.GzipCopyState = state
		}
		if res.PlainVCFHeader || res.GzipCopyState == gzipCopyOK {
			orderProb, online, completed := checkVCFOrderHandleResult(f, size, !res.PlainVCFHeader)
			res.RetryInspection = res.RetryInspection || !completed
			if online {
				res.OnlineOnly = true
				return res
			}
			res.VCFOrderProblem = orderProb
		}
	}
	return res
}

var vcfContigLineRe = regexp.MustCompile(`^##contig=<([^>]+)>`)

func parseVCFContigLengths(headerText string) map[string]int64 {
	contigs := make(map[string]int64)
	for _, line := range splitLinesCompat(headerText) {
		m := vcfContigLineRe.FindStringSubmatch(line)
		if m == nil {
			continue
		}
		var id string
		var length int64
		for _, part := range strings.Split(m[1], ",") {
			k, v, ok := strings.Cut(part, "=")
			if !ok {
				continue
			}
			switch strings.TrimSpace(k) {
			case "ID":
				id = strings.TrimSpace(v)
			case "length":
				if n, err := strconv.ParseInt(strings.TrimSpace(v), 10, 64); err == nil && n > 0 {
					length = n
				}
			}
		}
		if id != "" && length > 0 {
			contigs[id] = length
		}
	}
	return contigs
}

func inspectFASTQ(f *os.File) inspectedFile {
	res := inspectedFile{Kind: KindFASTQ, Indexable: false}
	var magic [2]byte
	n, err := io.ReadFull(f, magic[:])
	if err != nil && !errors.Is(err, io.EOF) && !errors.Is(err, io.ErrUnexpectedEOF) {
		if isDatalessReadRefused(err) {
			res.OnlineOnly = true
		}
		return res
	}
	if n < 2 || magic[0] != 0x1f || magic[1] != 0x8b {
		res.FastqUncompressed = true
	}
	return res
}

func inspectConsensusFASTA(f *os.File, kind FileKind, lowerName string) inspectedFile {
	res := inspectedFile{Kind: kind}
	compressed := strings.HasSuffix(lowerName, ".gz") || strings.HasSuffix(lowerName, ".bgz")
	if !compressed {
		res.Indexable = true
	}

	var headBytes []byte
	var magic [2]byte
	n, err := io.ReadFull(f, magic[:])
	if err != nil && !errors.Is(err, io.EOF) && !errors.Is(err, io.ErrUnexpectedEOF) {
		if isDatalessReadRefused(err) {
			res.OnlineOnly = true
		}
		return res
	}
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		return res
	}

	if n >= 2 && magic[0] == 0x1f && magic[1] == 0x8b {
		gz, err := gzip.NewReader(io.LimitReader(f, cfastaHeaderLimit*4+4096))
		if err != nil {
			res.Indexable = false
			return res
		}
		res.Indexable = isBGZFExtraBytes(gz.Header.Extra)
		headBytes, _ = io.ReadAll(io.LimitReader(gz, cfastaHeaderLimit))
		_ = gz.Close()
	} else {
		headBytes, _ = io.ReadAll(io.LimitReader(f, cfastaHeaderLimit))
	}

	var name string
	var mods map[string]string
	var ok bool
	if len(headBytes) >= 12 && bytes.Equal(headBytes[:4], []byte{'B', 'F', 'A', 0x01}) {
		hlen := int(binary.LittleEndian.Uint32(headBytes[8:12]))
		if hlen > 0 && 12+hlen <= len(headBytes) {
			name, mods, ok = parseFirstFASTAHeader(">" + string(headBytes[12:12+hlen]))
		}
	} else {
		name, mods, ok = parseFirstFASTAHeader(string(headBytes))
	}
	if !ok {
		return res
	}
	if lnStr := mods["LN"]; lnStr != "" {
		if ln, err := strconv.ParseInt(lnStr, 10, 64); err == nil && ln > 0 {
			res.Build = BuildFromContigLength(map[string]int64{name: ln})
		}
	}
	if ref := strings.TrimSpace(mods["reference"]); ref != "" {
		res.Ref = ref
		if res.Build == "" {
			res.Build = BuildFromText(ref)
		}
	}
	if rawCaller := strings.TrimSpace(mods["caller"]); rawCaller != "" {
		if canonical, ok := callerNames[strings.ToLower(rawCaller)]; ok {
			res.Caller = canonical
		} else {
			res.Caller = rawCaller
		}
	}
	return res
}

func zipTextHead(raw []byte, limit int64) ([]byte, bool) {
	// Match src/wgsextract_cli/server/library.py:_zip_text_head: inspect only the first
	// local file header and compressed payload from the bounded head read (never the
	// central directory at EOF).
	if len(raw) < 30 || !bytes.Equal(raw[:4], []byte{'P', 'K', 0x03, 0x04}) {
		return nil, false
	}
	method := binary.LittleEndian.Uint16(raw[8:10])
	nameLen := int(binary.LittleEndian.Uint16(raw[26:28]))
	extraLen := int(binary.LittleEndian.Uint16(raw[28:30]))
	if 30+nameLen > len(raw) {
		return nil, false
	}
	member := strings.ToLower(string(raw[30 : 30+nameLen]))
	if !strings.HasSuffix(member, ".txt") && !strings.HasSuffix(member, ".csv") && !strings.HasSuffix(member, ".tsv") {
		return nil, false
	}
	dataStart := 30 + nameLen + extraLen
	if dataStart > len(raw) {
		return nil, false
	}
	data := raw[dataStart:]
	switch method {
	case 0:
		return data, true
	case 8:
		fr := flate.NewReader(bytes.NewReader(data))
		defer fr.Close()
		out, err := io.ReadAll(io.LimitReader(fr, limit))
		if err != nil && !errors.Is(err, io.EOF) && !errors.Is(err, io.ErrUnexpectedEOF) && len(out) == 0 {
			return nil, false
		}
		return out, len(out) > 0
	default:
		return nil, false
	}
}

func inspectMicroarrayCandidate(f *os.File, parentName, name string, size int64) (inspectedFile, error) {
	lower := strings.ToLower(name)
	var head []byte
	var err error
	if strings.HasSuffix(lower, ".zip") {
		raw, rerr := io.ReadAll(io.LimitReader(f, rawHeaderLimit))
		if rerr != nil {
			if isDatalessReadRefused(rerr) {
				return inspectedFile{Kind: KindUnknown, OnlineOnly: true}, nil
			}
			return inspectedFile{}, nil
		}
		memberHead, ok := zipTextHead(raw, rawHeaderLimit)
		if !ok {
			return inspectedFile{}, nil
		}
		head = memberHead
	} else {
		head, err = readPossiblyGzippedHead(f, lower, rawHeaderLimit)
		if err != nil {
			if isDatalessReadRefused(err) {
				return inspectedFile{Kind: KindUnknown, OnlineOnly: true}, nil
			}
			return inspectedFile{}, nil
		}
	}
	if !looksLikeMicroarrayHead(head) {
		return inspectedFile{}, nil
	}
	if !strings.HasSuffix(lower, ".zip") && MayBeHeaderTemplate(parentName, name) && size > 0 && size < headerTemplateMaxBytes && IsHeaderOnlyMicroarray(head) {
		return inspectedFile{HeaderOnlySkipped: true}, nil
	}
	vendor, chip, build := rawHeaderIdentity(string(head))
	kit := formatKit(vendor, chip)
	return inspectedFile{
		Kind:      KindRAW,
		Build:     build,
		Kit:       kit,
		Indexable: false,
	}, nil
}

func inspectRawFile(f *os.File, parentName, name string, size int64) inspectedFile {
	head, err := readPossiblyGzippedHead(f, strings.ToLower(name), rawHeaderLimit)
	if err != nil {
		if isDatalessReadRefused(err) {
			return inspectedFile{Kind: KindRAW, OnlineOnly: true}
		}
		return inspectedFile{Kind: KindRAW}
	}
	if MayBeHeaderTemplate(parentName, name) && size > 0 && size < headerTemplateMaxBytes && IsHeaderOnlyMicroarray(head) {
		return inspectedFile{HeaderOnlySkipped: true}
	}
	vendor, chip, build := rawHeaderIdentity(string(head))
	return inspectedFile{
		Kind:      KindRAW,
		Build:     build,
		Kit:       formatKit(vendor, chip),
		Indexable: false,
	}
}

func readPossiblyGzippedHead(f *os.File, lowerName string, limit int64) ([]byte, error) {
	raw, err := io.ReadAll(io.LimitReader(f, limit))
	if err != nil {
		return nil, err
	}
	gzCandidate := strings.HasSuffix(lowerName, ".gz") || strings.HasSuffix(lowerName, ".bgz")
	if gzCandidate && len(raw) >= 2 && raw[0] == 0x1f && raw[1] == 0x8b {
		gz, err := gzip.NewReader(bytes.NewReader(raw))
		if err != nil {
			return nil, err
		}
		defer gz.Close()
		out, rerr := io.ReadAll(io.LimitReader(gz, limit))
		if rerr != nil && !errors.Is(rerr, io.EOF) && !errors.Is(rerr, io.ErrUnexpectedEOF) {
			return nil, rerr
		}
		return out, nil
	}
	return raw, nil
}

func looksLikeMicroarrayHead(head []byte) bool {
	lower := bytes.ToLower(head)
	for _, cue := range [][]byte{
		[]byte("23andme"),
		[]byte("ancestrydna"),
		[]byte("myheritage"),
		[]byte("living dna"),
	} {
		if bytes.Contains(lower, cue) {
			return true
		}
	}
	for _, line := range bytes.Split(lower, []byte{'\n'}) {
		cleaned := bytes.ReplaceAll(line, []byte{'"'}, nil)
		cleaned = bytes.TrimLeft(cleaned, "# \t")
		cleaned = bytes.ReplaceAll(cleaned, []byte{','}, []byte{'\t'})
		cols := bytes.Fields(cleaned)
		hasRSID, hasChrom, hasPos, hasGeno, hasA1, hasA2 := false, false, false, false, false, false
		for _, c := range cols {
			switch string(c) {
			case "rsid":
				hasRSID = true
			case "chromosome":
				hasChrom = true
			case "position":
				hasPos = true
			case "genotype", "result":
				hasGeno = true
			case "allele1":
				hasA1 = true
			case "allele2":
				hasA2 = true
			}
		}
		if hasRSID && hasChrom && hasPos && (hasGeno || (hasA1 && hasA2)) {
			return true
		}
	}
	return false
}

func rawHeaderIdentity(text string) (vendor, chip, build string) {
	for _, cue := range rawVendorCues {
		if cue.re.MatchString(text) {
			vendor = cue.name
			break
		}
	}
	for _, re := range rawChipCues {
		if m := re.FindStringSubmatch(text); m != nil {
			chip = m[1]
			break
		}
	}
	for _, cue := range rawBuildCues {
		if cue.re.MatchString(text) {
			build = cue.build
			break
		}
	}
	return vendor, chip, build
}

func formatKit(vendor, chip string) string {
	if vendor != "" && chip != "" && len(chip) <= 32 {
		return vendor + " " + chip
	}
	return vendor
}

// BuildFromChr1Length identifies human reference build from chr1/1 length,
// matching core/builds.py:build_from_chr1_length().
func BuildFromChr1Length(contigs map[string]int64) string {
	for _, name := range []string{"chr1", "1"} {
		if ln, ok := contigs[name]; ok {
			if build, found := chr1LengthBuilds[ln]; found {
				return build
			}
		}
	}
	return ""
}

// BuildFromContigLength identifies human reference build from chr1 or chrY contig length.
func BuildFromContigLength(contigs map[string]int64) string {
	if b := BuildFromChr1Length(contigs); b != "" {
		return b
	}
	for _, name := range []string{"chrY", "Y", "CHRY"} {
		if ln, ok := contigs[name]; ok {
			if build, found := chrYLengthBuilds[ln]; found {
				return build
			}
		}
	}
	return ""
}

// BuildFromText extracts a canonical build token from reference text or paths.
func BuildFromText(text string) string {
	for _, rule := range buildPathRules {
		if rule.re.MatchString(text) {
			return rule.build
		}
	}
	return ""
}

func buildFromVCFHeader(header string) string {
	sc := bufio.NewScanner(strings.NewReader(header))
	for sc.Scan() {
		line := strings.TrimRight(sc.Text(), "\r")
		if after, ok := strings.CutPrefix(line, "##reference="); ok {
			ref := strings.TrimSpace(after)
			// Only inspect the filename portion of ##reference= paths (#1243/#1346).
			base := filepath.Base(strings.TrimPrefix(ref, "file://"))
			if b := BuildFromText(base); b != "" {
				return b
			}
		}
	}
	return ""
}

// SequenceSignature computes the MD5 SN/LN signature matching calculate_bam_md5 in
// src/wgsextract_cli/core/variant_files.py.
func SequenceSignature(contigs map[string]int64, headerText string) string {
	// Check embedded MD5: in @CO / @RG lines first (matching calculate_bam_md5).
	if headerText != "" {
		for _, line := range strings.Split(headerText, "\n") {
			line = strings.TrimRight(line, "\r")
			if (strings.HasPrefix(line, "@CO") || strings.HasPrefix(line, "@RG")) && strings.Contains(line, "MD5:") {
				_, after, _ := strings.Cut(line, "MD5:")
				fields := strings.Fields(after)
				if len(fields) > 0 && len(fields[0]) == 32 {
					return fields[0]
				}
			}
		}
	}
	if len(contigs) == 0 {
		return ""
	}
	upperMap := make(map[string]int64, len(contigs))
	keys := make([]string, 0, len(contigs))
	for name, ln := range contigs {
		if name == "" || ln <= 0 {
			continue
		}
		up := strings.ToUpper(name)
		if _, exists := upperMap[up]; !exists {
			keys = append(keys, up)
		}
		upperMap[up] = ln
	}
	if len(keys) == 0 {
		return ""
	}
	sort.Strings(keys)
	var sb strings.Builder
	for _, k := range keys {
		fmt.Fprintf(&sb, "SN:%s\tLN:%d\n", k, upperMap[k])
	}
	sum := md5.Sum([]byte(sb.String()))
	return hex.EncodeToString(sum[:])
}

func alignmentSortOrder(header string) (bool, bool) {
	for _, line := range strings.Split(header, "\n") {
		line = strings.TrimRight(line, "\r")
		if !strings.HasPrefix(line, "@HD\t") {
			continue
		}
		for _, field := range strings.Split(line, "\t")[1:] {
			if so, ok := strings.CutPrefix(field, "SO:"); ok {
				switch so {
				case "coordinate":
					return true, true
				case "unsorted", "queryname":
					return false, true
				}
			}
		}
	}
	return false, false
}

func detectVCFCaller(header string) string {
	lower := strings.ToLower(header)
	var caller string
	switch {
	case strings.Contains(lower, "deepvariant") || deepVariantSourceRe.MatchString(header):
		caller = "deepvariant"
	case strings.Contains(lower, "mutect2"):
		caller = "mutect2"
	case strings.Contains(lower, "dragen"):
		caller = "dragen"
	case strings.Contains(lower, "clair3"):
		caller = "clair3"
	case strings.Contains(lower, "haplotypecaller") || strings.Contains(lower, "gatk"):
		caller = "gatk"
	case strings.Contains(lower, "freebayes"):
		caller = "freebayes"
	case strings.Contains(lower, "strelka"):
		caller = "strelka"
	case strings.Contains(lower, "bcftools"):
		caller = "bcftools"
	}
	if caller == "deepvariant" {
		if m := deepVariantVersionRe.FindStringSubmatch(header); m != nil {
			return "DeepVariant " + m[1]
		}
	}
	return callerNames[caller]
}

func parseFirstFASTAHeader(chunk string) (name string, modifiers map[string]string, ok bool) {
	for _, line := range strings.Split(chunk, "\n") {
		line = strings.TrimRight(line, "\r")
		if !strings.HasPrefix(line, ">") {
			continue
		}
		text := strings.TrimSpace(strings.TrimLeft(line, ">"))
		if text == "" {
			return "", nil, false
		}
		n, rest, _ := strings.Cut(text, " ")
		mods := make(map[string]string)
		for _, m := range cfastaModifierRe.FindAllStringSubmatch(rest, -1) {
			mods[strings.TrimSpace(m[1])] = strings.TrimSpace(m[2])
		}
		return n, mods, true
	}
	return "", nil, false
}

func isBGZFExtraBytes(extra []byte) bool {
	for i := 0; i+4 <= len(extra); {
		si1, si2 := extra[i], extra[i+1]
		slen := int(binary.LittleEndian.Uint16(extra[i+2 : i+4]))
		if i+4+slen > len(extra) {
			return false
		}
		if si1 == 'B' && si2 == 'C' && slen == 2 {
			return true
		}
		i += 4 + slen
	}
	return false
}

// indexCandidateNames returns candidate index sidecar filenames in the same directory
// matching core/artifact_facts.py:index_paths().
func indexCandidateNames(fileName string, kind FileKind) []string {
	if kind == KindCFASTA || kind == KindHFASTA {
		out := []string{fileName + ".fai"}
		lower := strings.ToLower(fileName)
		if strings.HasSuffix(lower, ".gz") || strings.HasSuffix(lower, ".bgz") {
			out = append(out, fileName+".gzi")
		}
		return out
	}
	var own string
	switch kind {
	case KindBAM:
		own = ".bai"
	case KindCRAM:
		own = ".crai"
	case KindVCF, KindGVCF:
		own = ".tbi"
	default:
		return nil
	}
	ext := filepath.Ext(fileName)
	stem := strings.TrimSuffix(fileName, ext)
	suffixes := []string{".csi", own}
	var out []string
	seen := make(map[string]struct{}, 4)
	for _, sfx := range suffixes {
		for _, cand := range []string{fileName + sfx, stem + sfx} {
			if cand == fileName || cand == sfx {
				continue
			}
			if _, ok := seen[cand]; ok {
				continue
			}
			seen[cand] = struct{}{}
			out = append(out, cand)
		}
	}
	return out
}

// evaluateIndexReadiness computes readiness.index ("present", "stale", "missing")
// using already-observed sibling index stamps from the same confined directory.
func evaluateIndexReadiness(fileName string, kind FileKind, fileMtimeNs int64, siblingIndexes map[string]FileStamp) string {
	if kind == KindCFASTA || kind == KindHFASTA {
		fai, ok := siblingIndexes[fileName+".fai"]
		if !ok {
			return "missing"
		}
		lower := strings.ToLower(fileName)
		if strings.HasSuffix(lower, ".gz") || strings.HasSuffix(lower, ".bgz") {
			gzi, gok := siblingIndexes[fileName+".gzi"]
			if !gok {
				return "missing"
			}
			minMtime := fai.MtimeNs
			if gzi.MtimeNs < minMtime {
				minMtime = gzi.MtimeNs
			}
			if minMtime < fileMtimeNs {
				return "stale"
			}
			return "present"
		}
		if fai.MtimeNs < fileMtimeNs {
			return "stale"
		}
		return "present"
	}

	candidates := indexCandidateNames(fileName, kind)
	if len(candidates) == 0 {
		return ""
	}
	foundAny := false
	fresh := false
	for _, cand := range candidates {
		if idxStamp, ok := siblingIndexes[cand]; ok {
			foundAny = true
			if idxStamp.MtimeNs >= fileMtimeNs {
				fresh = true
				break
			}
		}
	}
	if !foundAny {
		return "missing"
	}
	if fresh {
		return "present"
	}
	return "stale"
}
