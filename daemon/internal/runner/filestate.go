package runner

import (
	"archive/zip"
	"bufio"
	"bytes"
	"compress/gzip"
	"context"
	"encoding/binary"
	"errors"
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
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/hts"
)

const (
	maxVariantTextBytes            = 1 << 20 // 1 MiB
	maxVariantCompressedBytes      = 4 << 20 // 4 MiB
	maxGzipPrefixBytes             = 256 << 10
	gvcfSampleRecords              = 1000
	maxSAMHeaderBytes              = 256 << 10
	maxMicroarrayScanBytes         = 200 << 20 // 200 MiB compressed/file size cap
	maxMicroarrayDecompressedBytes = 256 << 20 // 256 MiB decompressed scan budget
	maxMicroarrayCacheEntries      = 256
)

var (
	endInfoPattern = regexp.MustCompile(`(^|;)END=\d`)
	symbolicRefAlt = map[string]struct{}{
		"<*>":       {},
		"<NON_REF>": {},
		"<X>":       {},
	}
)

// OnlineOnlyCheckFunc inspects platform metadata without opening or hydrating file content.
type OnlineOnlyCheckFunc func(ctx context.Context, filePath string) (bool, error)

// ContextWithFileState returns a shallow copy of cmdCtx populated with FileStateValues.
func ContextWithFileState(ctx context.Context, cmdCtx CommandContext, bundleRoot string, isOnlineOnly OnlineOnlyCheckFunc) (CommandContext, error) {
	vals, err := FileStateValues(ctx, cmdCtx, bundleRoot, isOnlineOnly)
	if err != nil {
		return cmdCtx, err
	}
	cp := cmdCtx
	cp.FileStateValues = vals
	return cp, nil
}

// FileStateValues computes per-path metadata flags (pathExtension, exists, fileSize, fileSizeGB,
// parentDir, isIndexed, isSorted, isUnaligned, isGvcf, isBgzf, isOnlineOnly).
// It ALWAYS checks online-only cloud placeholder status BEFORE opening any file so inspecting
// iCloud / OneDrive placeholders can never trigger unintended file downloads.
func FileStateValues(ctx context.Context, cmdCtx CommandContext, bundleRoot string, isOnlineOnly OnlineOnlyCheckFunc) (map[string]string, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	merged := make(map[string]any, len(cmdCtx.FieldValues)+len(cmdCtx.ConfigValues)+len(cmdCtx.RowValues))
	for k, v := range cmdCtx.FieldValues {
		merged[k] = v
	}
	for k, v := range cmdCtx.ConfigValues {
		merged[k] = v
	}
	for k, v := range cmdCtx.RowValues {
		merged[k] = v
	}

	out := make(map[string]string, len(merged)*11)
	for id, rawPath := range merged {
		vals, err := fileStateForPath(ctx, id, rawPath, bundleRoot, isOnlineOnly)
		if err != nil {
			return nil, err
		}
		for k, v := range vals {
			out[k] = v
		}
	}
	return out, nil
}

func fileStateForPath(ctx context.Context, id string, rawPath any, bundleRoot string, isOnlineOnly OnlineOnlyCheckFunc) (map[string]string, error) {
	vals := map[string]string{
		id + ".pathExtension":       "",
		id + ".isIndexed":           "false",
		id + ".isSorted":            "false",
		id + ".isUnaligned":         "false",
		id + ".isYOnly":             "false",
		id + ".isGvcf":              "false",
		id + ".isBgzf":              "false",
		id + ".isOnlineOnly":        "false",
		id + ".exists":              "false",
		id + ".fileSize":            "",
		id + ".fileSizeGB":          "",
		id + ".parentDir":           "",
		id + ".microarrayMissingY":  "false",
		id + ".microarrayMissingMt": "false",
	}
	paths := SplitPathList(rawPath)
	if len(paths) == 0 {
		return vals, nil
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}

	// Check online-only status across EVERY path in the list (not just the first),
	// failing closed on metadata errors.
	anyOnlineOnly := false
	for _, p := range paths {
		resPath := ResolveUserPath(p, bundleRoot)
		st, serr := os.Stat(resPath)
		if serr != nil {
			if errors.Is(serr, os.ErrNotExist) || isNotDirError(serr) || isNameTooLongError(serr) {
				continue
			}
			// Fail closed on unexpected stat errors.
			anyOnlineOnly = true
			break
		}
		if st.IsDir() {
			continue
		}
		if !st.Mode().IsRegular() {
			continue
		}
		online, oerr := isOnlineOnly(ctx, resPath)
		if oerr != nil || online {
			anyOnlineOnly = true
			break
		}
	}
	if anyOnlineOnly {
		vals[id+".isOnlineOnly"] = "true"
	}

	resolved := ResolveUserPath(paths[0], bundleRoot)
	ext := strings.ToLower(strings.TrimPrefix(filepath.Ext(resolved), "."))
	vals[id+".pathExtension"] = ext
	vals[id+".parentDir"] = filepath.Dir(resolved)

	info, err := os.Stat(resolved)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) || isNotDirError(err) {
			return vals, nil
		}
		vals[id+".isOnlineOnly"] = "true"
		return vals, nil
	}
	vals[id+".exists"] = "true"
	// Reject directories AND all other non-regular files (FIFOs, sockets, devices) before sniffing.
	if !info.Mode().IsRegular() {
		return vals, nil
	}

	vals[id+".fileSize"] = strconv.FormatInt(info.Size(), 10)
	vals[id+".fileSizeGB"] = fmt.Sprintf("%.2f", float64(info.Size())/1_073_741_824.0)

	// Index existence checks only stat sibling files (.bai/.crai/.tbi/.csi), never opening data.
	vKind := variantFileKind(resolved)
	if vKind != "" {
		vals[id+".isIndexed"] = strconv.FormatBool(isIndexedVariantFile(resolved, vKind))
	} else {
		vals[id+".isIndexed"] = strconv.FormatBool(isIndexedAlignment(resolved))
	}

	// Never open file content if any path in this field is online-only (or metadata failed).
	if anyOnlineOnly {
		return vals, nil
	}

	if vKind != "" {
		vals[id+".isBgzf"] = strconv.FormatBool(isBgzfVariantFile(resolved))
		vals[id+".isGvcf"] = strconv.FormatBool(isGvcfFile(resolved, vKind))
	}
	sorted, unaligned, yOnly := alignmentHeaderState(resolved)
	vals[id+".isSorted"] = strconv.FormatBool(sorted)
	vals[id+".isUnaligned"] = strconv.FormatBool(unaligned)
	vals[id+".isYOnly"] = strconv.FormatBool(yOnly)
	if vKind == "" && isMicroarrayCandidatePath(resolved) && info.Size() <= maxMicroarrayScanBytes {
		missingY, missingMt := microarrayLineageState(ctx, resolved, info)
		vals[id+".microarrayMissingY"] = strconv.FormatBool(missingY)
		vals[id+".microarrayMissingMt"] = strconv.FormatBool(missingMt)
	}
	return vals, nil
}

func isRegularFile(p string) bool {
	info, err := os.Stat(p)
	return err == nil && info.Mode().IsRegular()
}

func isIndexedAlignment(resolved string) bool {
	ext := strings.ToLower(filepath.Ext(resolved))
	var suffixes []string
	switch ext {
	case ".bam":
		suffixes = []string{".bai", ".csi"}
	case ".cram":
		suffixes = []string{".crai", ".csi"}
	default:
		return false
	}
	withoutExt := strings.TrimSuffix(resolved, filepath.Ext(resolved))
	for _, suf := range suffixes {
		if isRegularFile(resolved+suf) || isRegularFile(withoutExt+suf) {
			return true
		}
	}
	return false
}

func alignmentHeaderState(resolved string) (sorted, unaligned, yOnly bool) {
	ext := strings.ToLower(filepath.Ext(resolved))
	if ext != ".bam" && ext != ".cram" && ext != ".sam" {
		return false, false, false
	}
	nameYOnly := isYOnlyAlignmentName(resolved)
	if ext == ".sam" {
		text, complete := readSAMHeader(resolved)
		return isCoordinateSortedHeader(text), complete && isUnalignedHeader(text), nameYOnly || isYOnlyHeader(text)
	}
	info, err := hts.SniffFile(resolved)
	if err != nil || info == nil {
		return false, false, nameYOnly
	}
	if info.Format != hts.FormatBAM && info.Format != hts.FormatCRAM {
		return false, false, false
	}
	return isCoordinateSortedHeader(info.HeaderText), isUnalignedHeader(info.HeaderText), nameYOnly || isYOnlyHeader(info.HeaderText)
}

func isYOnlyAlignmentName(resolved string) bool {
	base := strings.ToLower(filepath.Base(resolved))
	for _, token := range []string{"_chry.", "_chry_", "_yonly", "_y_only", "bigy"} {
		if strings.Contains(base, token) {
			return true
		}
	}
	return false
}

func isYOnlyHeader(headerText string) bool {
	hasY := false
	hasOther := false
	for _, line := range strings.Split(headerText, "\n") {
		if !strings.HasPrefix(line, "@SQ\t") {
			continue
		}
		for _, field := range strings.Split(line, "\t")[1:] {
			if !strings.HasPrefix(field, "SN:") {
				continue
			}
			sn := strings.ToLower(strings.TrimPrefix(field, "SN:"))
			snTrim := strings.TrimPrefix(sn, "chr")
			switch {
			case snTrim == "y" || strings.HasPrefix(sn, "nc_000024") || strings.HasPrefix(sn, "cp086569"):
				hasY = true
			case snTrim == "x" ||
				(len(snTrim) >= 1 && len(snTrim) <= 2 && snTrim[0] >= '1' && snTrim[0] <= '9') ||
				isAutosomeOrXAccession(sn):
				hasOther = true
			}
		}
	}
	return hasY && !hasOther
}

func isAutosomeOrXAccession(sn string) bool {
	if strings.HasPrefix(sn, "nc_0000") && len(sn) >= 9 {
		num := sn[7:9]
		if num >= "01" && num <= "23" {
			return true
		}
	}
	if strings.HasPrefix(sn, "cp0682") && len(sn) >= 8 {
		num := sn[6:8]
		if num >= "55" && num <= "77" {
			return true
		}
	}
	return strings.HasPrefix(sn, "cp086568")
}

func readSAMHeader(filePath string) (string, bool) {
	var (
		text     string
		complete bool
	)
	_ = dataless.WithoutMaterialization(func() error {
		f, st, err := confined.OpenRegularReadOnlyNonBlocking(filePath)
		if err != nil {
			return err
		}
		defer f.Close()
		if st.Size() < 4 {
			return nil
		}
		limit := st.Size()
		if limit > maxSAMHeaderBytes {
			limit = maxSAMHeaderBytes
		}
		buf := make([]byte, limit)
		n, _ := io.ReadFull(f, buf)
		buf = buf[:n]
		if len(buf) == 0 || buf[0] != '@' {
			return nil
		}
		text = string(buf)
		complete = int64(n) == st.Size() || hasNonHeaderLine(text)
		return nil
	})
	return text, complete
}

func hasNonHeaderLine(text string) bool {
	for _, line := range strings.Split(strings.ReplaceAll(text, "\r\n", "\n"), "\n") {
		if line != "" && !strings.HasPrefix(line, "@") {
			return true
		}
	}
	return false
}

// IsCoordinateSortedHeader reports whether a SAM header contains @HD with SO:coordinate.
func IsCoordinateSortedHeader(headerText string) bool {
	return isCoordinateSortedHeader(headerText)
}

func isCoordinateSortedHeader(headerText string) bool {
	if headerText == "" {
		return false
	}
	for _, line := range strings.Split(strings.ReplaceAll(headerText, "\r\n", "\n"), "\n") {
		if !strings.HasPrefix(line, "@HD\t") {
			continue
		}
		for _, f := range strings.Split(line, "\t")[1:] {
			if f == "SO:coordinate" {
				return true
			}
		}
	}
	return false
}

// IsUnalignedHeader reports whether a SAM header has header lines but no @SQ reference lines.
func IsUnalignedHeader(headerText string) bool {
	return isUnalignedHeader(headerText)
}

func isUnalignedHeader(headerText string) bool {
	if headerText == "" {
		return false
	}
	hasHeader := false
	for _, line := range strings.Split(strings.ReplaceAll(headerText, "\r\n", "\n"), "\n") {
		if strings.HasPrefix(line, "@SQ\t") {
			return false
		}
		if strings.HasPrefix(line, "@") {
			hasHeader = true
		}
	}
	return hasHeader
}

func variantFileKind(resolved string) string {
	lower := strings.ToLower(resolved)
	switch {
	case strings.HasSuffix(lower, ".vcf"), strings.HasSuffix(lower, ".gvcf"):
		return "vcf"
	case strings.HasSuffix(lower, ".vcf.gz"), strings.HasSuffix(lower, ".vcf.bgz"), strings.HasSuffix(lower, ".gvcf.gz"):
		return "bgzf"
	case strings.HasSuffix(lower, ".bcf"):
		return "bcf"
	default:
		return ""
	}
}

func isIndexedVariantFile(resolved, kind string) bool {
	if kind != "bgzf" && kind != "bcf" {
		return false
	}
	lastDot := strings.LastIndex(resolved, ".")
	withoutLast := resolved
	if lastDot > 0 {
		withoutLast = resolved[:lastDot]
	}
	for _, suf := range []string{".tbi", ".csi"} {
		if isRegularFile(resolved+suf) || isRegularFile(withoutLast+suf) {
			return true
		}
	}
	return false
}

func isBgzfVariantFile(resolved string) bool {
	var ok bool
	_ = dataless.WithoutMaterialization(func() error {
		f, _, err := confined.OpenRegularReadOnlyNonBlocking(resolved)
		if err != nil {
			return err
		}
		defer f.Close()
		var hdr [12]byte
		if _, err := io.ReadFull(f, hdr[:]); err != nil {
			return nil
		}
		if hdr[0] != 0x1f || hdr[1] != 0x8b || (hdr[3]&4) == 0 {
			return nil
		}
		xlen := int(binary.LittleEndian.Uint16(hdr[10:12]))
		if xlen <= 0 || xlen > 65535 {
			return nil
		}
		extra := make([]byte, xlen)
		if _, err := io.ReadFull(f, extra); err != nil {
			return nil
		}
		ok = bgzfBlockSize(extra) > 0
		return nil
	})
	return ok
}

func bgzfBlockSize(extra []byte) int {
	for off := 0; off+4 <= len(extra); {
		subLen := int(binary.LittleEndian.Uint16(extra[off+2 : off+4]))
		if off+4+subLen > len(extra) {
			return 0
		}
		if extra[off] == 'B' && extra[off+1] == 'C' && subLen == 2 {
			return int(binary.LittleEndian.Uint16(extra[off+4:off+6])) + 1
		}
		off += 4 + subLen
	}
	return 0
}

func isGvcfFile(resolved, kind string) bool {
	var result bool
	_ = dataless.WithoutMaterialization(func() error {
		data, err := readVariantPrefix(resolved, kind)
		if err != nil || len(data) == 0 {
			return nil
		}
		if kind == "bcf" {
			result = isGvcfText(bcfHeaderText(data), false) || bcfHasReferenceBlock(data)
			return nil
		}
		result = isGvcfText(string(data), true)
		return nil
	})
	return result
}

func readVariantPrefix(filePath, kind string) ([]byte, error) {
	f, _, err := confined.OpenRegularReadOnlyNonBlocking(filePath)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	if kind == "vcf" {
		return io.ReadAll(io.LimitReader(f, maxVariantTextBytes))
	}
	// Try gzip/BGZF decompression bounded to maxVariantTextBytes.
	gz, err := gzip.NewReader(io.LimitReader(f, maxVariantCompressedBytes))
	if err != nil {
		return nil, err
	}
	defer gz.Close()
	data, err := io.ReadAll(io.LimitReader(gz, maxVariantTextBytes))
	if len(data) > 0 {
		return data, nil
	}
	if err != nil && !errors.Is(err, io.EOF) && !errors.Is(err, io.ErrUnexpectedEOF) {
		return nil, err
	}
	return data, nil
}

func isGvcfText(text string, withRecords bool) bool {
	lines := strings.Split(strings.ReplaceAll(text, "\r\n", "\n"), "\n")
	hasEnd := false
	declaresSymbolic := false
	for _, line := range lines {
		if !strings.HasPrefix(line, "##") {
			continue
		}
		if strings.HasPrefix(line, "##wgseReferenceEvidence=") || strings.HasPrefix(line, "##GVCFBlock") {
			return true
		}
		if strings.HasPrefix(line, "##INFO=<ID=END,") {
			hasEnd = true
		}
		for alt := range symbolicRefAlt {
			inner := alt[1 : len(alt)-1]
			if strings.HasPrefix(line, "##ALT=<ID="+inner+",") {
				declaresSymbolic = true
			}
		}
	}
	if !withRecords {
		return false
	}
	if !declaresSymbolic {
		for alt := range symbolicRefAlt {
			if strings.Contains(text, alt) {
				declaresSymbolic = true
				break
			}
		}
	}
	if !hasEnd && !declaresSymbolic {
		return false
	}
	seen := 0
	for _, line := range lines {
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		seen++
		if seen > gvcfSampleRecords {
			break
		}
		fields := strings.Split(line, "\t")
		if len(fields) < 8 {
			continue
		}
		for _, alt := range strings.Split(fields[4], ",") {
			if _, ok := symbolicRefAlt[alt]; ok {
				return true
			}
		}
		if fields[4] == "." && endInfoPattern.MatchString(fields[7]) {
			return true
		}
	}
	return false
}

func bcfHeaderText(data []byte) string {
	if len(data) < 9 || !bytes.Equal(data[:3], []byte("BCF")) {
		return ""
	}
	hdrLen := int(binary.LittleEndian.Uint32(data[5:9]))
	end := 9 + hdrLen
	if end > len(data) {
		end = len(data)
	}
	return string(data[9:end])
}

func bcfTypedSpan(data []byte, offset int) (start, end int, ok bool) {
	if offset >= len(data) {
		return 0, 0, false
	}
	desc := data[offset]
	typ := desc & 0x0f
	count := int(desc >> 4)
	start = offset + 1
	if count == 15 {
		if start >= len(data) {
			return 0, 0, false
		}
		lenType := data[start] & 0x0f
		start++
		switch lenType {
		case 1:
			if start+1 > len(data) {
				return 0, 0, false
			}
			count = int(int8(data[start]))
			start++
		case 2:
			if start+2 > len(data) {
				return 0, 0, false
			}
			count = int(int16(binary.LittleEndian.Uint16(data[start : start+2])))
			start += 2
		default:
			if start+4 > len(data) {
				return 0, 0, false
			}
			count = int(int32(binary.LittleEndian.Uint32(data[start : start+4])))
			start += 4
		}
	}
	if count < 0 {
		return 0, 0, false
	}
	elemSize := 4
	if typ == 1 || typ == 7 {
		elemSize = 1
	} else if typ == 2 {
		elemSize = 2
	}
	end = start + count*elemSize
	if end > len(data) {
		return 0, 0, false
	}
	return start, end, true
}

func bcfHasReferenceBlock(data []byte) bool {
	if len(data) < 9 || !bytes.Equal(data[:3], []byte("BCF")) {
		return false
	}
	offset := 9 + int(binary.LittleEndian.Uint32(data[5:9]))
	for rec := 0; rec < gvcfSampleRecords && offset+8 <= len(data); rec++ {
		sharedLen := int(binary.LittleEndian.Uint32(data[offset : offset+4]))
		indivLen := int(binary.LittleEndian.Uint32(data[offset+4 : offset+8]))
		shared := offset + 8
		if sharedLen < 24 || shared+sharedLen > len(data) {
			break
		}
		span := int32(binary.LittleEndian.Uint32(data[shared+8 : shared+12]))
		alleleCount := int(binary.LittleEndian.Uint32(data[shared+16:shared+20]) >> 16)
		_, cursor, ok := bcfTypedSpan(data, shared+24)
		if !ok {
			break
		}
		var alts []string
		for i := 0; i < alleleCount; i++ {
			st, en, ok := bcfTypedSpan(data, cursor)
			if !ok {
				break
			}
			if i > 0 {
				alts = append(alts, string(data[st:en]))
			}
			cursor = en
		}
		if len(alts) > 0 {
			allSym := true
			for _, a := range alts {
				if _, ok := symbolicRefAlt[a]; !ok {
					allSym = false
					break
				}
			}
			if allSym {
				return true
			}
		} else if span > 1 {
			return true
		}
		offset = shared + sharedLen + indivLen
	}
	return false
}

func isNotDirError(err error) bool {
	if err == nil {
		return false
	}
	msg := strings.ToLower(err.Error())
	return strings.Contains(msg, "not a directory")
}

func isNameTooLongError(err error) bool {
	if err == nil {
		return false
	}
	msg := strings.ToLower(err.Error())
	return strings.Contains(msg, "file name too long") || strings.Contains(msg, "filename or extension is too long")
}

type microarrayLineageCacheKey struct {
	path    string
	size    int64
	modTime int64
}

type microarrayLineageResult struct {
	missingY  bool
	missingMt bool
}

var (
	microarrayLineageMu    sync.Mutex
	microarrayLineageCache = make(map[microarrayLineageCacheKey]microarrayLineageResult)
)

func isMicroarrayCandidatePath(p string) bool {
	lower := strings.ToLower(p)
	if strings.HasSuffix(lower, ".zip") {
		return true
	}
	lower = strings.TrimSuffix(lower, ".gz")
	for _, ext := range []string{".txt", ".csv", ".tsv", ".raw"} {
		if strings.HasSuffix(lower, ext) {
			return true
		}
	}
	return false
}

func microarrayLineageState(ctx context.Context, resolved string, info os.FileInfo) (missingY, missingMt bool) {
	if ctx.Err() != nil {
		return false, false
	}
	key := microarrayLineageCacheKey{
		path:    resolved,
		size:    info.Size(),
		modTime: info.ModTime().UnixNano(),
	}
	microarrayLineageMu.Lock()
	if cached, ok := microarrayLineageCache[key]; ok {
		microarrayLineageMu.Unlock()
		return cached.missingY, cached.missingMt
	}
	microarrayLineageMu.Unlock()

	missingY, missingMt, completed := scanMicroarrayLineage(ctx, resolved)
	if !completed {
		return false, false
	}

	microarrayLineageMu.Lock()
	if len(microarrayLineageCache) >= maxMicroarrayCacheEntries {
		clear(microarrayLineageCache)
	}
	microarrayLineageCache[key] = microarrayLineageResult{missingY: missingY, missingMt: missingMt}
	microarrayLineageMu.Unlock()
	return missingY, missingMt
}

func scanMicroarrayLineage(ctx context.Context, resolved string) (missingY, missingMt, completed bool) {
	if ctx.Err() != nil {
		return false, false, false
	}
	remaining := int64(maxMicroarrayDecompressedBytes)
	lower := strings.ToLower(resolved)
	_ = dataless.WithoutMaterialization(func() error {
		f, st, err := confined.OpenRegularReadOnlyNonBlocking(resolved)
		if err != nil {
			completed = false
			return err
		}
		defer f.Close()
		if st.Size() > maxMicroarrayScanBytes {
			completed = false
			return nil
		}

		if strings.HasSuffix(lower, ".zip") {
			zr, err := zip.NewReader(f, st.Size())
			if err != nil {
				completed = true
				return nil
			}
			for _, member := range zr.File {
				if ctx.Err() != nil || remaining <= 0 {
					completed = false
					return nil
				}
				if member.FileInfo().IsDir() || strings.HasPrefix(filepath.Base(member.Name), ".") || strings.Contains(member.Name, "__MACOSX/") {
					continue
				}
				rc, err := member.Open()
				if err != nil {
					continue
				}
				mY, mMt, isMicroarray, ok := scanMicroarrayReader(ctx, rc, &remaining)
				_ = rc.Close()
				if !ok {
					completed = false
					return nil
				}
				if isMicroarray {
					missingY, missingMt, completed = mY, mMt, true
					return nil
				}
			}
			completed = true
			return nil
		}

		var reader io.Reader = f
		if strings.HasSuffix(lower, ".gz") {
			gz, err := gzip.NewReader(f)
			if err != nil {
				completed = true
				return nil
			}
			defer gz.Close()
			reader = gz
		}
		mY, mMt, isMicroarray, ok := scanMicroarrayReader(ctx, reader, &remaining)
		if !ok {
			completed = false
			return nil
		}
		if isMicroarray {
			missingY, missingMt = mY, mMt
		}
		completed = true
		return nil
	})
	return missingY, missingMt, completed
}

type countingReader struct {
	r         io.Reader
	remaining *int64
	exceeded  bool
}

func (c *countingReader) Read(p []byte) (int, error) {
	if *c.remaining <= 0 {
		var probe [1]byte
		n, err := c.r.Read(probe[:])
		if n > 0 {
			c.exceeded = true
			return 0, io.EOF
		}
		return 0, err
	}
	if int64(len(p)) > *c.remaining {
		p = p[:*c.remaining]
	}
	n, err := c.r.Read(p)
	*c.remaining -= int64(n)
	return n, err
}

func scanMicroarrayReader(ctx context.Context, r io.Reader, remaining *int64) (missingY, missingMt, isMicroarray, completed bool) {
	cr := &countingReader{r: r, remaining: remaining}
	scanner := bufio.NewScanner(cr)
	scanner.Buffer(make([]byte, 64*1024), 1<<20)
	validRows := 0
	hasY := false
	hasMt := false
	lineCount := 0
	for scanner.Scan() {
		lineCount++
		if lineCount&0x3ff == 0 && ctx.Err() != nil {
			return false, false, false, false
		}
		line := strings.TrimSpace(scanner.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		var fields []string
		if strings.ContainsRune(line, '\t') {
			fields = strings.Split(line, "\t")
		} else if strings.ContainsRune(line, ',') {
			fields = strings.Split(line, ",")
		} else {
			fields = strings.Fields(line)
		}
		if len(fields) < 4 || len(fields) > 5 {
			continue
		}
		posStr := strings.Trim(strings.TrimSpace(fields[2]), "\"'")
		pos, err := strconv.Atoi(posStr)
		if err != nil || pos <= 0 {
			continue
		}
		validRows++
		chrom := strings.ToUpper(strings.Trim(strings.TrimSpace(fields[1]), "\"'"))
		chrom = strings.TrimPrefix(chrom, "CHR")
		isY := chrom == "Y" || chrom == "24"
		isMt := chrom == "MT" || chrom == "M" || chrom == "26"
		if !isY && !isMt {
			continue
		}
		var gt string
		if len(fields) == 5 {
			a1 := strings.Trim(strings.TrimSpace(fields[3]), "\"'")
			a2 := strings.Trim(strings.TrimSpace(fields[4]), "\"'")
			gt = strings.ToUpper(a1 + a2)
		} else {
			gt = strings.ToUpper(strings.Trim(strings.TrimSpace(fields[3]), "\"'"))
		}
		if isHaploidCalledSNV(gt) {
			if isY {
				hasY = true
			}
			if isMt {
				hasMt = true
			}
			if hasY && hasMt {
				return false, false, true, true
			}
		}
	}
	if ctx.Err() != nil || cr.exceeded || scanner.Err() != nil {
		return false, false, false, false
	}
	if validRows < 10 {
		return false, false, false, true
	}
	return !hasY, !hasMt, true, true
}

func isHaploidCalledSNV(gt string) bool {
	if len(gt) == 0 || len(gt) > 2 {
		return false
	}
	first := gt[0]
	if first != 'A' && first != 'C' && first != 'G' && first != 'T' {
		return false
	}
	for i := 1; i < len(gt); i++ {
		if gt[i] != first {
			return false
		}
	}
	return true
}
