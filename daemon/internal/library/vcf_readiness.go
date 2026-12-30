package library

import (
	"bufio"
	"bytes"
	"compress/flate"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	vcfProbeHeaderLimit int64 = 16 << 20 // 16 MiB (HEADER_BYTES in core/vcf_repair.py)
	vcfCopyCheckBytes   int64 = 16 << 20 // 16 MiB (COPY_BYTES in core/vcf_repair.py)
	maxVerdictFileBytes int64 = 2 << 20  // 2 MiB (_BYTES in library_variant_facts.py)
	maxVerdictEntries         = 256

	unsortedVCFMessage = "This VCF isn't sorted by position within contiguous contig blocks. Sort it before making an indexed copy."
	invalidVCFPosMsg   = "This VCF contains a record with an invalid position. Review it before making an indexed copy."
	unverifiedEOFMsg   = "The BGZF end marker is missing. The file's completeness could not be verified. Get a fresh copy from where it came from."
	gzipTruncatedMsg   = "This compressed file is cut off or damaged. Get a fresh copy from where it came from."
	notBGZFMessage     = "This VCF isn't BGZF. Make a separate BGZF copy before indexing it."
)

// Exact 28-byte BGZF empty-block EOF marker (BGZF_EOF in core/alignment/splice.py).
var bgzfEOFMarker = []byte{
	0x1f, 0x8b, 0x08, 0x04, 0x00, 0x00, 0x00, 0x00,
	0x00, 0xff, 0x06, 0x00, 0x42, 0x43, 0x02, 0x00,
	0x1b, 0x00, 0x03, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x00, 0x00, 0x00,
}

// Exact 38-byte CRAM 3.0 EOF container (CRAM3_EOF in core/alignment/splice.py).
var cram3EOFMarker = []byte{
	0x0f, 0x00, 0x00, 0x00, 0xff, 0xff, 0xff, 0xff,
	0x0f, 0xe0, 0x45, 0x4f, 0x46, 0x00, 0x00, 0x00,
	0x00, 0x01, 0x00, 0x05, 0xbd, 0xd9, 0x4f, 0x00,
	0x01, 0x00, 0x06, 0x06, 0x01, 0x00, 0x01, 0x00,
	0x01, 0x00, 0xee, 0x63, 0x01, 0x4b,
}

var (
	vcfFileformatLineRe = regexp.MustCompile(`^##fileformat=VCFv[0-9]+\.[0-9]+$`)
	bcftoolsCombineRe   = regexp.MustCompile(`(?m)^##bcftools_(merge|concat)Command=(.+)$`)
	variantSourceSfxRe  = regexp.MustCompile(`(?i)\.(?:vcf(?:\.gz|\.bgz)?|bcf|gvcf(?:\.gz|\.bgz)?)$`)
	forcedSamplePfxRe   = regexp.MustCompile(`^(?:[2-9]:|[1-9]\d+:)`)
	vcfRequiredCols     = []string{"#CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO"}
	vcfCopySuffixes     = []string{".vcf", ".vcf.gz", ".vcf.bgz"}
	vcfSortOutputRules  = []struct {
		suffix string
		out    string
	}{
		{".g.vcf.gz", "_sorted.g.vcf.gz"},
		{".g.vcf.bgz", "_sorted.g.vcf.gz"},
		{".g.vcf", "_sorted.g.vcf.gz"},
		{".gvcf.gz", "_sorted.gvcf.gz"},
		{".gvcf.bgz", "_sorted.gvcf.gz"},
		{".gvcf", "_sorted.gvcf.gz"},
		{".vcf.gz", "_sorted.vcf.gz"},
		{".vcf.bgz", "_sorted.vcf.gz"},
		{".vcf", "_sorted.vcf.gz"},
		{".bcf", "_sorted.vcf.gz"},
	}
)

type gzipCopyState uint8

const (
	gzipCopyUnknown gzipCopyState = iota
	gzipCopyOK
	gzipCopyDeferred
	gzipCopyTruncated
)

// VariantHeader captures sample IDs and any explicit bcftools merge/concat input
// filenames from a VCF header.
type VariantHeader struct {
	Samples      []string
	Operation    string
	Inputs       []string
	ForceSamples bool
}

// VariantVerdict mirrors VariantProblem(code, message) from library_variant_facts.py.
type VariantVerdict struct {
	Code    string
	Message string
}

// VariantVerdictsSnapshot holds a bounded read-only snapshot of library-variant-facts.json.
type VariantVerdictsSnapshot struct {
	Stamp    *FileStamp
	Verdicts map[string]VariantVerdict
}

func variantVerdictsPathForRegistry(registryPath string) string {
	if strings.TrimSpace(registryPath) == "" {
		return ""
	}
	return filepath.Join(filepath.Dir(registryPath), "library-variant-facts.json")
}

func readVariantVerdictsFile(ctx context.Context, path string, isOnlineOnly func(context.Context, string) (bool, error)) VariantVerdictsSnapshot {
	if path == "" {
		return VariantVerdictsSnapshot{}
	}
	var snap VariantVerdictsSnapshot
	_ = dataless.WithoutMaterialization(func() error {
		dirFD, err := confined.OpenDirNoFollow(filepath.Dir(path))
		if err != nil {
			return nil
		}
		defer dirFD.Close()

		base := filepath.Base(path)
		preMeta, err := confined.StatChildNoFollow(dirFD, base)
		if err != nil || preMeta.IsSymlink || !preMeta.IsRegular || preMeta.IsOnlineOnly {
			return nil
		}
		if isOnlineOnly != nil {
			if online, oerr := isOnlineOnly(ctx, path); oerr != nil || online {
				return nil
			}
		}
		preStamp := stampFromMeta(preMeta)
		if preMeta.Size <= 0 || preMeta.Size > maxVerdictFileBytes {
			snap = VariantVerdictsSnapshot{Stamp: &preStamp}
			return nil
		}

		f, err := confined.OpenChildFileNoFollow(dirFD, base, false)
		if err != nil {
			return nil
		}
		defer f.Close()

		meta, err := confined.FileHandleMeta(f)
		if err != nil || meta.IsSymlink || !meta.IsRegular || meta.IsOnlineOnly {
			return nil
		}
		stamp := stampFromMeta(meta)
		if stamp != preStamp {
			return nil
		}
		if meta.Size <= 0 || meta.Size > maxVerdictFileBytes {
			snap = VariantVerdictsSnapshot{Stamp: &stamp}
			return nil
		}
		raw, err := io.ReadAll(io.LimitReader(f, maxVerdictFileBytes+1))
		if err != nil || int64(len(raw)) > maxVerdictFileBytes {
			if isDatalessReadRefused(err) {
				return nil
			}
			snap = VariantVerdictsSnapshot{Stamp: &stamp}
			return nil
		}
		var saved map[string][]any
		if err := json.Unmarshal(raw, &saved); err != nil || saved == nil {
			snap = VariantVerdictsSnapshot{Stamp: &stamp}
			return nil
		}
		out := make(map[string]VariantVerdict, len(saved))
		for k, v := range saved {
			if len(out) >= maxVerdictEntries {
				break
			}
			if len(v) != 2 {
				continue
			}
			code, ok1 := v[0].(string)
			msg, ok2 := v[1].(string)
			if !ok1 || !ok2 || (code != "variant_eof_missing" && code != "variant_truncated") {
				continue
			}
			out[k] = VariantVerdict{Code: code, Message: msg}
		}
		snap = VariantVerdictsSnapshot{Stamp: &stamp, Verdicts: out}
		return nil
	})
	return snap
}

// variantVerdictKeyWithTime matches library_variant_facts.py:_key(path, stamp):
// sha256(b"vcf-end-v2\0" + os.fsencode(path.resolve()) + b":" + repr(stamp).encode()).hexdigest().
// Preserve unsigned volume IDs and the complete Windows FileIdInfo inode.
func variantVerdictKeyWithTime(path string, stamp FileStamp, timeNs int64) string {
	resolved := path
	if r, err := filepath.EvalSymlinks(path); err == nil && r != "" {
		resolved = r
	} else if abs, err := filepath.Abs(path); err == nil && abs != "" {
		resolved = filepath.Clean(abs)
	}
	inode, ok := stamp.PythonInode()
	if !ok {
		return ""
	}
	stampRepr := fmt.Sprintf("(%d, %s, %d, %d, %d)", stamp.Dev, inode, stamp.Size, stamp.MtimeNs, timeNs)
	var buf bytes.Buffer
	buf.WriteString("vcf-end-v2\x00")
	buf.WriteString(resolved)
	buf.WriteByte(':')
	buf.WriteString(stampRepr)
	sum := sha256.Sum256(buf.Bytes())
	return hex.EncodeToString(sum[:])
}

func variantVerdictKey(path string, stamp FileStamp) string {
	// Python 3.12+ os.stat().st_ctime_ns is ChangeTime (CtimeNs) on Windows and POSIX.
	timeNs := stamp.CtimeNs
	if timeNs == 0 {
		timeNs = stamp.BirthTimeNs
	}
	return variantVerdictKeyWithTime(path, stamp, timeNs)
}

func (s VariantVerdictsSnapshot) lookupForStamp(path string, stamp FileStamp) (VariantVerdict, bool) {
	if _, known := stamp.PythonInode(); !known {
		return VariantVerdict{}, false
	}
	if v, ok := s.Verdicts[variantVerdictKey(path, stamp)]; ok {
		return v, true
	}
	if stamp.BirthTimeNs != 0 && stamp.BirthTimeNs != stamp.CtimeNs {
		if v, ok := s.Verdicts[variantVerdictKeyWithTime(path, stamp, stamp.BirthTimeNs)]; ok {
			return v, true
		}
	}
	return VariantVerdict{}, false
}

func (s VariantVerdictsSnapshot) Lookup(path string, stamp FileStamp) (VariantVerdict, bool) {
	if len(s.Verdicts) == 0 {
		return VariantVerdict{}, false
	}
	if v, ok := s.lookupForStamp(path, stamp); ok {
		return v, true
	}
	// Legacy Windows handle stamps can pair a 64-bit file index with a
	// 32-bit volume serial. A wider file ID comes from FileIdInfo, which
	// supplies the full serial too. Its low bits cannot identify the volume.
	if stamp.Ino128 == "" && stamp.Dev > 0xFFFFFFFF {
		lowDev := stamp
		lowDev.Dev = uint64(uint32(stamp.Dev))
		if v, ok := s.lookupForStamp(path, lowDev); ok {
			return v, true
		}
	}
	return VariantVerdict{}, false
}

type vcfProbeResult struct {
	RetryInspection bool
	HeaderText      string
	Plain           bool
	BGZF            bool
	Problem         string
	OnlineOnly      bool
}

// probeVCFHeaderHandle implements core/vcf_repair.py:probe_vcf_header() on an already-open
// regular file handle (no symlink traversal, zero cloud materialization).
func probeVCFHeaderHandle(f io.ReadSeeker, size int64) vcfProbeResult {
	if size == 0 {
		return vcfProbeResult{Problem: "This file is empty (0 bytes)."}
	}
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		if isDatalessReadRefused(err) {
			return vcfProbeResult{OnlineOnly: true, RetryInspection: true}
		}
		return vcfProbeResult{Problem: "The VCF header could not be read. Check the original file.", RetryInspection: true}
	}
	var magic [2]byte
	n, err := io.ReadFull(f, magic[:])
	if err != nil && !errors.Is(err, io.EOF) && !errors.Is(err, io.ErrUnexpectedEOF) {
		if isDatalessReadRefused(err) {
			return vcfProbeResult{OnlineOnly: true, RetryInspection: true}
		}
		return vcfProbeResult{Problem: "The VCF header could not be read. Check the original file.", RetryInspection: true}
	}
	if n == 0 {
		return vcfProbeResult{Problem: "This file is empty (0 bytes)."}
	}
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		if isDatalessReadRefused(err) {
			return vcfProbeResult{OnlineOnly: true, RetryInspection: true}
		}
		return vcfProbeResult{Problem: "The VCF header could not be read. Check the original file.", RetryInspection: true}
	}

	isGzip := n >= 2 && magic[0] == 0x1f && magic[1] == 0x8b
	var (
		reader io.Reader = f
		gz     *gzip.Reader
		isBGZF bool
	)
	if isGzip {
		var gerr error
		gz, gerr = gzip.NewReader(io.LimitReader(f, vcfProbeHeaderLimit+1))
		if gerr != nil {
			if isDatalessReadRefused(gerr) {
				return vcfProbeResult{OnlineOnly: true, RetryInspection: true}
			}
			return vcfProbeResult{Problem: "The VCF header could not be read. Check the original file.", RetryInspection: !gzipFormatError(gerr)}
		}
		defer gz.Close()
		isBGZF = isBGZFExtraBytes(gz.Header.Extra)
		reader = gz
	}

	headerText, hitLimit, rerr := readVCFHeaderLines(reader, vcfProbeHeaderLimit)
	if rerr != nil {
		if isDatalessReadRefused(rerr) {
			return vcfProbeResult{OnlineOnly: true, RetryInspection: true}
		}
		return vcfProbeResult{Problem: "The VCF header could not be read. Check the original file.", RetryInspection: !isGzip || !gzipFormatError(rerr)}
	}
	if hitLimit {
		return vcfProbeResult{Problem: "The VCF header exceeds the 16 MiB inspection limit."}
	}

	lines := splitLinesCompat(headerText)
	if len(lines) == 0 ||
		!vcfFileformatLineRe.MatchString(lines[0]) ||
		!strings.HasPrefix(lines[len(lines)-1], "#CHROM\t") {
		return vcfProbeResult{
			Problem: "This isn't a complete VCF: it has no header line (##fileformat / #CHROM). It may be an excerpt.",
		}
	}
	columns := strings.Split(lines[len(lines)-1], "\t")
	if len(columns) < 8 {
		return vcfProbeResult{Problem: "The VCF header has an invalid column list."}
	}
	for i := 0; i < 8; i++ {
		if columns[i] != vcfRequiredCols[i] {
			return vcfProbeResult{Problem: "The VCF header has an invalid column list."}
		}
	}
	if len(columns) > 8 {
		if len(columns) < 10 || columns[8] != "FORMAT" {
			return vcfProbeResult{Problem: "The VCF header has an invalid column list."}
		}
		for _, sample := range columns[9:] {
			if sample == "" {
				return vcfProbeResult{Problem: "The VCF header has an invalid column list."}
			}
		}
	}

	return vcfProbeResult{
		HeaderText: headerText,
		Plain:      !isGzip,
		BGZF:       isBGZF,
	}
}

func readVCFHeaderLines(r io.Reader, limit int64) (string, bool, error) {
	lr := io.LimitReader(r, limit+1)
	br := bufio.NewReaderSize(lr, 32<<10)
	var out bytes.Buffer
	var total int64
	for {
		peek, perr := br.Peek(1)
		if len(peek) > 0 && peek[0] != '#' {
			break
		}
		if perr != nil && len(peek) == 0 {
			if errors.Is(perr, io.EOF) {
				break
			}
			return "", false, perr
		}
		line, err := br.ReadBytes('\n')
		if len(line) > 0 {
			total += int64(len(line))
			if total > limit {
				return "", true, nil
			}
			out.Write(line)
			if bytes.HasPrefix(line, []byte("#CHROM\t")) {
				break
			}
		}
		if err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			return "", false, err
		}
	}
	return out.String(), false, nil
}

func splitLinesCompat(s string) []string {
	if s == "" {
		return nil
	}
	raw := strings.Split(s, "\n")
	if len(raw) > 0 && raw[len(raw)-1] == "" {
		raw = raw[:len(raw)-1]
	}
	for i, line := range raw {
		raw[i] = strings.TrimSuffix(line, "\r")
	}
	return raw
}

// checkBGZFEOFMissing checks whether an already-open BGZF file lacks the 28-byte EOF block.
func checkBGZFEOFMissing(f io.ReadSeeker, size int64) (missing bool, onlineOnly bool, verified bool) {
	if size < int64(len(bgzfEOFMarker)) {
		return true, false, true
	}
	if _, err := f.Seek(-int64(len(bgzfEOFMarker)), io.SeekEnd); err != nil {
		if isDatalessReadRefused(err) {
			return false, true, false
		}
		return false, false, false
	}
	var tail [28]byte
	if _, err := io.ReadFull(f, tail[:]); err != nil {
		if isDatalessReadRefused(err) {
			return false, true, false
		}
		return false, false, false
	}
	return !bytes.Equal(tail[:], bgzfEOFMarker), false, true
}

// checkAlignmentTrailerOK mirrors repair_hints.py:alignment_indexable() on an already-open handle.
func checkAlignmentTrailerOK(f *os.File, kind FileKind, size int64) bool {
	marker := bgzfEOFMarker
	if kind == KindCRAM {
		if _, err := f.Seek(0, io.SeekStart); err != nil {
			return false
		}
		var hdr [5]byte
		if _, err := io.ReadFull(f, hdr[:]); err != nil {
			return false
		}
		if !bytes.HasPrefix(hdr[:4], []byte("CRAM")) {
			return false
		}
		if hdr[4] != 0x03 {
			return true // Older CRAM versions use a different trailer.
		}
		marker = cram3EOFMarker
	}
	if size < int64(len(marker)) {
		return false
	}
	if _, err := f.Seek(-int64(len(marker)), io.SeekEnd); err != nil {
		return false
	}
	tail := make([]byte, len(marker))
	if _, err := io.ReadFull(f, tail); err != nil {
		return false
	}
	return bytes.Equal(tail, marker)
}

// checkGzipCopyHandle mirrors core/vcf_repair.py:_gzip_copy_problem().
func checkGzipCopyHandle(f io.ReadSeeker, size int64) (state gzipCopyState, onlineOnly bool, completed bool) {
	if size > vcfCopyCheckBytes {
		return gzipCopyDeferred, false, true
	}
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		if isDatalessReadRefused(err) {
			return gzipCopyUnknown, true, false
		}
		return gzipCopyUnknown, false, false
	}
	gz, err := gzip.NewReader(io.LimitReader(f, vcfCopyCheckBytes+1))
	if err != nil {
		if isDatalessReadRefused(err) {
			return gzipCopyUnknown, true, false
		}
		if gzipFormatError(err) {
			return gzipCopyTruncated, false, true
		}
		return gzipCopyUnknown, false, false
	}
	defer gz.Close()

	remaining := vcfCopyCheckBytes
	buf := make([]byte, 256<<10)
	for {
		want := int64(len(buf))
		if remaining+1 < want {
			want = remaining + 1
		}
		n, rerr := gz.Read(buf[:want])
		remaining -= int64(n)
		if remaining < 0 {
			return gzipCopyDeferred, false, true
		}
		if rerr != nil {
			if errors.Is(rerr, io.EOF) {
				return gzipCopyOK, false, true
			}
			if isDatalessReadRefused(rerr) {
				return gzipCopyUnknown, true, false
			}
			if gzipFormatError(rerr) {
				return gzipCopyTruncated, false, true
			}
			return gzipCopyUnknown, false, false
		}
	}
}

// checkVCFOrderHandle mirrors core/vcf_repair.py:vcf_order_problem().
func checkVCFOrderHandle(f io.ReadSeeker, size int64, compressed bool) (string, bool) {
	problem, online, _ := checkVCFOrderHandleResult(f, size, compressed)
	return problem, online
}

func checkVCFOrderHandleResult(f io.ReadSeeker, size int64, compressed bool) (problem string, onlineOnly bool, completed bool) {
	if size > vcfCopyCheckBytes {
		return "", false, true
	}
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		if isDatalessReadRefused(err) {
			return "", true, false
		}
		return "The VCF could not be read to check its sort order.", false, false
	}
	var reader io.Reader = f
	if compressed {
		gz, err := gzip.NewReader(io.LimitReader(f, vcfCopyCheckBytes+1))
		if err != nil {
			if isDatalessReadRefused(err) {
				return "", true, false
			}
			if gzipFormatError(err) {
				return "", false, true
			}
			return "The VCF could not be read to check its sort order.", false, false
		}
		defer gz.Close()
		reader = gz
	}
	br := bufio.NewReaderSize(io.LimitReader(reader, vcfCopyCheckBytes+1), 64<<10)
	seen := make(map[string]struct{})
	var current string
	var previous int64
	remaining := vcfCopyCheckBytes
	for {
		line, err := br.ReadBytes('\n')
		// ReadBytes may return a partial record together with a failed read.
		if err != nil && !errors.Is(err, io.EOF) {
			if isDatalessReadRefused(err) {
				return "", true, false
			}
			if compressed && gzipFormatError(err) {
				return "", false, true
			}
			return "The VCF could not be read to check its sort order.", false, false
		}
		if len(line) > 0 {
			remaining -= int64(len(line))
			if remaining < 0 {
				return "", false, true
			}
			if line[0] != '#' && len(bytes.TrimSpace(line)) > 0 {
				tab1 := bytes.IndexByte(line, '\t')
				if tab1 <= 0 {
					return invalidVCFPosMsg, false, true
				}
				contig := string(line[:tab1])
				rest := line[tab1+1:]
				tab2 := bytes.IndexByte(rest, '\t')
				if tab2 <= 0 || tab2 > 20 {
					return invalidVCFPosMsg, false, true
				}
				posBytes := rest[:tab2]
				if !allASCIIDigits(posBytes) {
					return invalidVCFPosMsg, false, true
				}
				pos, perr := strconv.ParseInt(string(posBytes), 10, 64)
				if perr != nil {
					return invalidVCFPosMsg, false, true
				}
				if contig != current {
					if _, dup := seen[contig]; dup {
						return unsortedVCFMessage, false, true
					}
					seen[contig] = struct{}{}
					current = contig
					previous = pos
				} else if pos < previous {
					return unsortedVCFMessage, false, true
				} else {
					previous = pos
				}
			}
		}
		if errors.Is(err, io.EOF) {
			return "", false, true
		}
	}
}

func allASCIIDigits(b []byte) bool {
	if len(b) == 0 {
		return false
	}
	for _, ch := range b {
		if ch < '0' || ch > '9' {
			return false
		}
	}
	return true
}

// parseVariantHeader extracts sample names and bcftools source filenames from a VCF header.
func parseVariantHeader(headerText string) *VariantHeader {
	var columns []string
	for _, line := range splitLinesCompat(headerText) {
		if strings.HasPrefix(line, "#CHROM\t") {
			columns = strings.Split(line, "\t")
			break
		}
	}
	var samples []string
	if len(columns) > 9 {
		samples = columns[9:]
	}
	if len(samples) > 128 {
		return nil
	}
	for _, s := range samples {
		if len(s) > 256 {
			return nil
		}
	}
	matches := bcftoolsCombineRe.FindAllStringSubmatch(headerText, -1)
	if len(matches) == 0 {
		return &VariantHeader{Samples: samples}
	}
	last := matches[len(matches)-1]
	operation := last[1]
	command := last[2]
	if idx := strings.Index(command, "; Date="); idx >= 0 {
		command = command[:idx]
	}
	if idx := strings.Index(command, "; date="); idx >= 0 {
		command = command[:idx]
	}
	tokens, ok := shlexSplitNoEscape(command)
	if !ok || len(tokens) == 0 || tokens[0] != operation {
		return &VariantHeader{Samples: samples}
	}
	var inputs []string
	forceSamples := false
	for i := 1; i < len(tokens); i++ {
		tok := tokens[i]
		switch tok {
		case "-o", "--output", "-O", "--output-type", "--threads":
			i++ // skip flag value
		case "--force-samples":
			if operation != "merge" {
				return &VariantHeader{Samples: samples}
			}
			forceSamples = true
		case "--no-version", "-Oz", "-Ob", "-Ov", "-Ou":
			continue
		default:
			if !strings.HasPrefix(tok, "-") && variantSourceSfxRe.MatchString(tok) {
				inputs = append(inputs, windowsOrPOSIXBase(tok))
			} else {
				return &VariantHeader{Samples: samples}
			}
		}
	}
	if len(inputs) < 2 || len(inputs) > 24 {
		return &VariantHeader{Samples: samples}
	}
	seen := make(map[string]struct{}, len(inputs))
	for _, name := range inputs {
		if _, dup := seen[name]; dup {
			return &VariantHeader{Samples: samples}
		}
		seen[name] = struct{}{}
	}
	return &VariantHeader{
		Samples:      samples,
		Operation:    operation,
		Inputs:       inputs,
		ForceSamples: forceSamples,
	}
}

// shlexSplitNoEscape matches Python's shlex.shlex(s, posix=True) with escape="",
// commenters="", whitespace_split=True.
func shlexSplitNoEscape(s string) ([]string, bool) {
	var tokens []string
	var cur strings.Builder
	inToken := false
	var quote byte
	for i := 0; i < len(s); i++ {
		ch := s[i]
		if quote != 0 {
			if ch == quote {
				quote = 0
			} else {
				cur.WriteByte(ch)
			}
			continue
		}
		switch ch {
		case ' ', '\t', '\r', '\n':
			if inToken {
				tokens = append(tokens, cur.String())
				cur.Reset()
				inToken = false
			}
		case '\'', '"':
			quote = ch
			inToken = true
		default:
			cur.WriteByte(ch)
			inToken = true
		}
	}
	if quote != 0 {
		return nil, false
	}
	if inToken {
		tokens = append(tokens, cur.String())
	}
	return tokens, true
}

func windowsOrPOSIXBase(raw string) string {
	trimmed := strings.TrimRight(raw, `/\`)
	if trimmed == "" {
		return ""
	}
	idx := strings.LastIndexAny(trimmed, `/\`)
	if idx < 0 {
		return trimmed
	}
	return trimmed[idx+1:]
}

// relateVariantSources links multi-sample/merged VCFs to candidate source files.
func relateVariantSources(people []LibraryPerson, headers map[string]*VariantHeader) {
	if len(headers) == 0 {
		return
	}
	for i := range people {
		files := people[i].Files
		counts := make(map[string]int, len(files))
		for _, f := range files {
			counts[f.Name]++
		}
		ready := make(map[string]*VariantHeader, len(files))
		for _, f := range files {
			if counts[f.Name] != 1 {
				continue
			}
			hdr, ok := headers[f.ID]
			if !ok || hdr == nil {
				continue
			}
			if f.Readiness != nil && f.Readiness.Index == "present" && f.Readiness.VariantProblem == "" {
				ready[f.Name] = hdr
			}
		}
		for j := range files {
			f := &files[j]
			if f.Readiness == nil || f.Readiness.VariantProblem == "" {
				continue
			}
			hdr, ok := headers[f.ID]
			if !ok || hdr == nil || len(hdr.Inputs) == 0 {
				continue
			}
			allPresent := true
			for _, name := range hdr.Inputs {
				if _, exists := ready[name]; !exists {
					allPresent = false
					break
				}
			}
			if allPresent && matchingVariantSamples(hdr, ready) {
				f.Readiness.PossibleSources = append([]string(nil), hdr.Inputs...)
			}
		}
	}
}

func matchingVariantSamples(hdr *VariantHeader, ready map[string]*VariantHeader) bool {
	if hdr.Operation == "concat" {
		for _, name := range hdr.Inputs {
			if !sameStringSlice(ready[name].Samples, hdr.Samples) {
				return false
			}
		}
		return true
	}
	expected := make(map[string]int)
	for _, name := range hdr.Inputs {
		for _, s := range ready[name].Samples {
			expected[s]++
		}
	}
	actual := make(map[string]int, len(hdr.Samples))
	for _, s := range hdr.Samples {
		actual[s]++
	}
	if equalIntCounts(actual, expected) {
		return true
	}
	if !hdr.ForceSamples {
		return false
	}
	// Strip forced numeric prefixes only from extras that don't already match.
	adjusted := make(map[string]int, len(actual))
	for k, v := range actual {
		exp := expected[k]
		if v <= exp {
			adjusted[k] += v
		} else {
			if exp > 0 {
				adjusted[k] += exp
			}
			stripped := forcedSamplePfxRe.ReplaceAllString(k, "")
			adjusted[stripped] += v - exp
		}
	}
	return equalIntCounts(adjusted, expected)
}

func equalIntCounts(a, b map[string]int) bool {
	if len(a) != len(b) {
		return false
	}
	for k, v := range a {
		if b[k] != v {
			return false
		}
	}
	return true
}

func hasVCFCopySuffix(name string) bool {
	lower := strings.ToLower(name)
	for _, sfx := range vcfCopySuffixes {
		if strings.HasSuffix(lower, sfx) {
			return true
		}
	}
	return false
}

func hasVCFSortSuffix(name string) bool {
	lower := strings.ToLower(name)
	for _, rule := range vcfSortOutputRules {
		if strings.HasSuffix(lower, rule.suffix) {
			return true
		}
	}
	return false
}

func vcfSortDestination(path string) string {
	dir := filepath.Dir(path)
	name := filepath.Base(path)
	lower := strings.ToLower(name)
	for _, rule := range vcfSortOutputRules {
		if strings.HasSuffix(lower, rule.suffix) {
			return filepath.Join(dir, name[:len(name)-len(rule.suffix)]+rule.out)
		}
	}
	ext := filepath.Ext(name)
	stem := strings.TrimSuffix(name, ext)
	return filepath.Join(dir, stem+"_sorted.vcf.gz")
}

func vcfCopyCompanions(destination string) []string {
	ext := filepath.Ext(destination)
	stem := strings.TrimSuffix(destination, ext)
	out := make([]string, 0, 4)
	for _, idxExt := range []string{".tbi", ".csi"} {
		out = append(out, destination+idxExt)
		if stem+idxExt != destination+idxExt {
			out = append(out, stem+idxExt)
		}
	}
	return out
}

func pathLexists(p string) bool {
	_, err := os.Lstat(p)
	return err == nil
}

// vcfCopyNamesTakenMessage matches core/vcf_repair.py:COPY_NAMES_TAKEN.
const vcfCopyNamesTakenMessage = "Other files or indexes already use this file's compressed and sorted copy names, and none could be confirmed as a copy of it. Move or rename them to make a new copy."

// folderNotWritableMessage matches core/vcf_repair.py:FOLDER_NOT_WRITABLE.
const folderNotWritableMessage = "The file's folder isn't writable."

// applyVCFCopyConflictReadiness handles a plain VCF whose compressed copy name is taken by a file
// that isn't a confirmed copy. It reports true when a sorted copy (vcf/sort new_copy) can be written
// under its own free name instead; otherwise it explains why no copy can be made, so the Library never
// offers a fix whose preflight refuses (#2888). The writability check is the one vcf/sort's own
// preflight makes (core/vcf_repair.py:sorted_copy_refusal).
// Matches core/vcf_repair.py:copy_conflict_repair().
func applyVCFCopyConflictReadiness(readiness *LibraryReadiness, filePath, conflict string, normAllowedRoots []string) bool {
	readiness.IndexBlocker = conflict
	dest := vcfSortDestination(filePath)
	if !pathAllowedInRoots(dest, normAllowedRoots) {
		return false
	}
	for _, comp := range vcfCopyCompanions(dest) {
		if !pathAllowedInRoots(comp, normAllowedRoots) {
			return false
		}
	}
	if vcfSortConflict(dest) != "" {
		readiness.IndexBlocker = vcfCopyNamesTakenMessage
		if reason := sortedVCFCopySizeBlocker(filePath, normAllowedRoots); reason != "" {
			readiness.IndexBlocker = reason
		}
		return false
	}
	if !isDirWritable(filepath.Dir(dest)) {
		readiness.IndexBlocker = folderNotWritableMessage
		return false
	}
	return true
}

func vcfCopyConflict(destination string) string {
	if pathLexists(destination) {
		return "A compressed file with this name already exists. It won't be replaced."
	}
	for _, cand := range vcfCopyCompanions(destination) {
		if pathLexists(cand) {
			return "An existing index uses the compressed copy's name. It won't be replaced."
		}
	}
	return ""
}

func vcfSortConflict(destination string) string {
	if pathLexists(destination) {
		return "A sorted file with this name already exists. It won't be replaced."
	}
	for _, cand := range vcfCopyCompanions(destination) {
		if pathLexists(cand) {
			return "An existing index uses the sorted copy's name. It won't be replaced."
		}
	}
	return ""
}

func pathAllowedInRoots(path string, normRoots []string) bool {
	if path == "" || len(normRoots) == 0 {
		return false
	}
	clean := filepath.Clean(path)
	for _, r := range normRoots {
		if clean == r || isPathWithinRoot(clean, r) {
			return true
		}
	}
	return false
}

// indexAccessProblem ports src/wgsextract_cli/server/index_access.py:index_access_problem().
func indexAccessProblem(filePath string, kind FileKind, normAllowedRoots []string) string {
	lower := strings.ToLower(filepath.Base(filePath))
	var suffixes []string
	switch kind {
	case KindBAM:
		suffixes = []string{".bai", ".csi"}
	case KindCRAM:
		suffixes = []string{".crai"}
	case KindVCF, KindGVCF:
		suffixes = []string{".tbi", ".csi"}
	case KindCFASTA, KindHFASTA:
		if strings.HasSuffix(lower, ".gz") || strings.HasSuffix(lower, ".bgz") {
			suffixes = []string{".fai", ".gzi"}
		} else {
			suffixes = []string{".fai"}
		}
	default:
		return ""
	}

	parent := filepath.Dir(filePath)
	parentAllowed := pathAllowedInRoots(parent, normAllowedRoots)
	if !parentAllowed {
		allSidecarsAllowed := true
		for _, sfx := range suffixes {
			if !pathAllowedInRoots(filePath+sfx, normAllowedRoots) {
				allSidecarsAllowed = false
				break
			}
		}
		if !allSidecarsAllowed {
			return "The file's folder isn't allowed for writes by this app."
		}
	}
	if !isDirWritable(parent) {
		return "The file's folder isn't writable. Use a copy in a writable folder to make an index."
	}

	ext := filepath.Ext(filePath)
	stem := strings.TrimSuffix(filePath, ext)
	dirFD, derr := confined.OpenDirNoFollow(parent)
	if derr != nil {
		return "The existing index couldn't be inspected."
	}
	defer dirFD.Close()

	for _, sfx := range suffixes {
		var sidecars []string
		if kind == KindCFASTA || kind == KindHFASTA {
			sidecars = []string{filePath + sfx}
		} else {
			sidecars = []string{filePath + sfx, stem + sfx}
		}
		for _, sc := range sidecars {
			if sc == filePath {
				continue
			}
			meta, serr := confined.StatChildNoFollow(dirFD, filepath.Base(sc))
			if serr != nil {
				if errors.Is(serr, os.ErrNotExist) {
					continue
				}
				return "The existing index couldn't be inspected."
			}
			if !pathAllowedInRoots(sc, normAllowedRoots) || meta.IsSymlink || !meta.IsRegular || (meta.Nlink > 1) {
				return "An index name beside this file is already used by a link or other nonstandard file."
			}
		}
	}
	return ""
}

func makeRepairHint(op, filePath string, params map[string]any) map[string]any {
	return map[string]any{
		"op":     op,
		"path":   filePath,
		"params": params,
	}
}

func applyVCFSortReadiness(readiness *LibraryReadiness, filePath string, normAllowedRoots []string) bool {
	f := false
	readiness.CoordinateSorted = &f
	if hasVCFSortSuffix(filepath.Base(filePath)) {
		dest := vcfSortDestination(filePath)
		if !pathAllowedInRoots(filepath.Dir(filePath), normAllowedRoots) {
			readiness.IndexBlocker = unsortedVCFMessage
			return true
		}
		allAllowed := pathAllowedInRoots(dest, normAllowedRoots)
		if allAllowed {
			for _, comp := range vcfCopyCompanions(dest) {
				if !pathAllowedInRoots(comp, normAllowedRoots) {
					allAllowed = false
					break
				}
			}
		}
		if !allAllowed {
			readiness.IndexBlocker = "The sorted copy's location isn't allowed for writes by this app."
		} else if conflict := vcfSortConflict(dest); conflict != "" {
			readiness.IndexBlocker = conflict
			if readiness.PlainVCF {
				if reason := sortedVCFCopySizeBlocker(filePath, normAllowedRoots); reason != "" {
					readiness.IndexBlocker = reason
				}
			}
		} else if !isDirWritable(filepath.Dir(dest)) {
			readiness.IndexBlocker = "The file's folder isn't writable."
		} else {
			readiness.IndexBlocker = ""
			readiness.QuickSort = true
		}
		return false
	}
	readiness.IndexBlocker = unsortedVCFMessage
	return true
}

// checkVCFOrderOnDisk performs a bounded sort-order check on a local BGZF VCF whose
// index is missing or stale (without materializing cloud-offline files).
func checkVCFOrderOnDisk(filePath string, expectedStamp FileStamp, compressed bool) (problem string, completed bool) {
	if expectedStamp.Size > vcfCopyCheckBytes {
		return "", true
	}
	problem = "The VCF could not be read to check its sort order."
	policyErr := dataless.WithoutMaterialization(func() error {
		dirFD, err := confined.OpenDirNoFollow(filepath.Dir(filePath))
		if err != nil {
			return nil
		}
		defer dirFD.Close()
		f, err := confined.OpenChildFileNoFollow(dirFD, filepath.Base(filePath), false)
		if err != nil {
			return nil
		}
		defer f.Close()
		meta, err := confined.FileHandleMeta(f)
		if err != nil || !meta.IsRegular || meta.IsOnlineOnly || stampFromMeta(meta) != expectedStamp {
			return nil
		}
		var online bool
		problem, online, completed = checkVCFOrderHandleResult(f, meta.Size, compressed)
		if online {
			problem = "The VCF could not be read to check its sort order."
		}
		return nil
	})
	return problem, completed && policyErr == nil
}

// These errors describe stable compressed bytes, not a failed filesystem read.
func gzipFormatError(err error) bool {
	var corrupt flate.CorruptInputError
	return errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) || errors.Is(err, gzip.ErrHeader) || errors.Is(err, gzip.ErrChecksum) || errors.As(err, &corrupt)
}
