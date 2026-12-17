package viewer

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/binary"
	"errors"
	"io"
	"os"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const metadataReadLimit int64 = 32 << 20 // 32 MiB

var bedCommentRe = regexp.MustCompile(`^(?:#|track(?:\s|$)|browser(?:\s|$))`)

type metadataReader struct {
	file  *os.File
	size  int64
	bytes int64
}

func (mr *metadataReader) read(offset, length int64) ([]byte, error) {
	if offset < 0 || length < 0 || offset > MaxSafeJSInteger || length > MaxSafeJSInteger ||
		offset+length > mr.size || mr.bytes+length > metadataReadLimit {
		return nil, errors.New("invalid or oversized metadata")
	}
	mr.bytes += length
	buf := make([]byte, length)
	if length == 0 {
		return buf, nil
	}
	var n int
	var err error
	scopeErr := dataless.WithoutRecall(func() error {
		n, err = mr.file.ReadAt(buf, offset)
		return nil
	})
	if scopeErr != nil {
		return nil, scopeErr
	}
	if err != nil && (!errors.Is(err, io.EOF) || int64(n) != length) {
		return nil, errors.New("truncated metadata")
	}
	if int64(n) != length {
		return nil, errors.New("truncated metadata")
	}
	return buf, nil
}

// ValidateTrackRecord validates a single BED or bedGraph record against reference contig lengths,
// matching validateTrackRecord in gui/app/shared/viewer-track-records.ts.
func ValidateTrackRecord(columns []string, format string, reference map[string]int64) error {
	var contig, first, last, value string
	if len(columns) > 0 {
		contig = columns[0]
	}
	if len(columns) > 1 {
		first = columns[1]
	}
	if len(columns) > 2 {
		last = columns[2]
	}
	if len(columns) > 3 {
		value = columns[3]
	}
	length, ok := reference[contig]
	if !ok {
		return &FileError{Code: "trackContigs"}
	}
	if !digitsOnlyRe.MatchString(first) || !digitsOnlyRe.MatchString(last) {
		return &FileError{Code: "trackInvalid"}
	}
	start, err1 := strconv.ParseInt(first, 10, 64)
	end, err2 := strconv.ParseInt(last, 10, 64)
	if err1 != nil || err2 != nil || start < 0 || end < start || end > length ||
		start > MaxSafeJSInteger || end > MaxSafeJSInteger {
		return &FileError{Code: "trackInvalid"}
	}
	if format == "bedgraph" {
		if end == start || strings.TrimSpace(value) == "" {
			return &FileError{Code: "trackInvalid"}
		}
		fv, ferr := strconv.ParseFloat(strings.TrimSpace(value), 64)
		if ferr != nil || !isSafeJSFloat(fv) {
			return &FileError{Code: "trackInvalid"}
		}
	}
	if format == "bed" && len(columns) >= 10 {
		rawCount := columns[9]
		if !digitsOnlyRe.MatchString(rawCount) {
			return &FileError{Code: "trackInvalid"}
		}
		count, cerr := strconv.ParseInt(rawCount, 10, 64)
		if cerr != nil || count < 1 || count > MaxSafeJSInteger {
			return &FileError{Code: "trackInvalid"}
		}
		rawSizes := ""
		rawStarts := ""
		if len(columns) > 10 {
			rawSizes = strings.TrimSuffix(columns[10], ",")
		}
		if len(columns) > 11 {
			rawStarts = strings.TrimSuffix(columns[11], ",")
		}
		sizes := strings.Split(rawSizes, ",")
		starts := strings.Split(rawStarts, ",")
		if int64(len(sizes)) != count || int64(len(starts)) != count {
			return &FileError{Code: "trackInvalid"}
		}
		span := end - start
		for i := range sizes {
			szStr, stStr := sizes[i], starts[i]
			if !digitsOnlyRe.MatchString(szStr) || !digitsOnlyRe.MatchString(stStr) {
				return &FileError{Code: "trackInvalid"}
			}
			sz, errA := strconv.ParseInt(szStr, 10, 64)
			st, errB := strconv.ParseInt(stStr, 10, 64)
			if errA != nil || errB != nil || sz < 1 || st < 0 ||
				sz > MaxSafeJSInteger || st > MaxSafeJSInteger || st+sz > span {
				return &FileError{Code: "trackInvalid"}
			}
		}
	}
	return nil
}

// ValidateViewerTrack performs bounded metadata validation for a user-supplied BED, bedGraph, or bigWig track.
// Matches validateViewerTrack in gui/app/web/src/server/viewer-track-metadata.ts.
func ValidateViewerTrack(file, format, index string, reference map[string]int64) error {
	vf, err := openLocalViewerFile(context.Background(), file, nil, false, false, nil)
	if err != nil {
		return &FileError{Code: "trackInvalid"}
	}
	defer vf.Close()

	var idxFile *os.File
	var idxSize int64
	if index != "" {
		ivf, ierr := openLocalViewerFile(context.Background(), index, nil, false, false, nil)
		if ierr != nil {
			return &FileError{Code: "trackInvalid"}
		}
		defer ivf.Close()
		idxFile = ivf.file
		idxSize = ivf.meta.Size
	}
	return ValidateViewerTrackHandles(vf.file, vf.meta.Size, format, idxFile, idxSize, reference)
}

// ValidateViewerTrackHandles validates a user-supplied track directly from already-verified open handles.
func ValidateViewerTrackHandles(handle *os.File, size int64, format string, indexHandle *os.File, indexSize int64, reference map[string]int64) error {
	if handle == nil {
		return &FileError{Code: "trackInvalid"}
	}
	reader := &metadataReader{file: handle, size: size}

	var verr error
	switch {
	case format == "bigwig":
		verr = validateBigWig(reader, reference, false)
	case indexHandle != nil:
		verr = validateBGZF(reader)
		if verr == nil {
			indexed, terr := TabixContigsFromFile(indexHandle, indexSize, size, TabixPresetBed)
			if terr != nil {
				verr = terr
			} else {
				verr = checkTrackContigs(indexed, reference)
			}
		}
	default:
		if size > metadataReadLimit {
			return &FileError{Code: "trackTooLarge"}
		}
		content, rerr := reader.read(0, size)
		if rerr != nil {
			verr = rerr
		} else if len(content) >= 2 && content[0] == 0x1f && content[1] == 0x8b {
			return &FileError{Code: "trackCompression"}
		} else {
			verr = validateIntervals(string(content), format, reference)
		}
	}
	if verr == nil {
		return nil
	}
	var fe *FileError
	if errors.As(verr, &fe) {
		return fe
	}
	return &FileError{Code: "trackInvalid"}
}

// ValidateReferenceAnnotation performs bounded validation for auto-discovered reference library
// annotations (allowing chr/no-chr contig aliases). Matches validateReferenceAnnotation in viewer-track-metadata.ts.
func ValidateReferenceAnnotation(file, format, index string, reference map[string]int64) bool {
	vf, err := openLocalViewerFile(context.Background(), file, nil, false, false, nil)
	if err != nil {
		return false
	}
	defer vf.Close()

	var idxFile *os.File
	var idxSize int64
	if index != "" {
		ivf, ierr := openLocalViewerFile(context.Background(), index, nil, false, false, nil)
		if ierr != nil {
			return false
		}
		defer ivf.Close()
		idxFile = ivf.file
		idxSize = ivf.meta.Size
	}
	return ValidateReferenceAnnotationHandles(vf.file, vf.meta.Size, format, idxFile, idxSize, reference)
}

// ValidateReferenceAnnotationHandles validates a reference annotation directly from already-verified open handles.
func ValidateReferenceAnnotationHandles(handle *os.File, size int64, format string, indexHandle *os.File, indexSize int64, reference map[string]int64) bool {
	if handle == nil {
		return false
	}
	reader := &metadataReader{file: handle, size: size}
	if format == "bigwig" {
		return validateBigWig(reader, reference, true) == nil
	}
	if indexHandle == nil {
		return false
	}
	if err := validateBGZF(reader); err != nil {
		return false
	}
	preset := TabixPresetRsidTab
	if format == "vcf" {
		preset = TabixPresetVCF
	}
	indexed, err := TabixContigsFromFile(indexHandle, indexSize, size, preset)
	if err != nil {
		return false
	}
	for _, name := range indexed {
		for _, alias := range ContigAliases(name) {
			if _, ok := reference[alias]; ok {
				return true
			}
		}
	}
	return false
}

func checkTrackContigs(names []string, reference map[string]int64) error {
	if len(names) == 0 {
		return errors.New("no contigs")
	}
	for _, name := range names {
		if name == "" {
			return errors.New("empty contig")
		}
		if _, ok := reference[name]; !ok {
			return &FileError{Code: "trackContigs"}
		}
	}
	return nil
}

func validateIntervals(content, format string, reference map[string]int64) error {
	records := 0
	for _, line := range strings.Split(strings.ReplaceAll(content, "\r\n", "\n"), "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" || bedCommentRe.MatchString(line) {
			continue
		}
		if err := ValidateTrackRecord(strings.Fields(trimmed), format, reference); err != nil {
			return err
		}
		records++
	}
	if records == 0 {
		return errors.New("empty track")
	}
	return nil
}

func validateBGZF(reader *metadataReader) error {
	header, err := reader.read(0, 12)
	if err != nil {
		return err
	}
	if header[0] != 31 || header[1] != 139 || header[2] != 8 || header[3] != 4 {
		return &FileError{Code: "trackCompression"}
	}
	xlen := int64(binary.LittleEndian.Uint16(header[10:12]))
	extra, err := reader.read(12, xlen)
	if err != nil {
		return err
	}
	for off := 0; off+4 <= len(extra); {
		subLen := int(binary.LittleEndian.Uint16(extra[off+2 : off+4]))
		if off+4+subLen > len(extra) {
			break
		}
		if extra[off] == 'B' && extra[off+1] == 'C' && subLen == 2 {
			bsize := int64(binary.LittleEndian.Uint16(extra[off+4:off+6])) + 1
			block, err := reader.read(0, bsize)
			if err != nil {
				return err
			}
			gz, err := gzip.NewReader(bytes.NewReader(block))
			if err != nil {
				return err
			}
			inflated, rerr := io.ReadAll(io.LimitReader(gz, 65536+1))
			cerr := gz.Close()
			if rerr != nil || cerr != nil || len(inflated) == 0 || len(inflated) > 65536 {
				return errors.New("invalid BGZF block")
			}
			return nil
		}
		off += 4 + subLen
	}
	return &FileError{Code: "trackCompression"}
}

func validateBigWig(reader *metadataReader, reference map[string]int64, allowAliases bool) error {
	header, err := reader.read(0, 64)
	if err != nil {
		return err
	}
	little := binary.LittleEndian.Uint32(header[0:4]) == 0x888ffc26
	var bo binary.ByteOrder = binary.BigEndian
	if little {
		bo = binary.LittleEndian
	}
	if bo.Uint32(header[0:4]) != 0x888ffc26 {
		return errors.New("not bigWig")
	}
	uint64Val := func(buf []byte, off int) (int64, error) {
		v := bo.Uint64(buf[off : off+8])
		if v > uint64(MaxSafeJSInteger) {
			return 0, errors.New("bigWig offset overflow")
		}
		return int64(v), nil
	}
	dataOffset, err := uint64Val(header, 16)
	if err != nil {
		return err
	}
	indexOffset, err := uint64Val(header, 24)
	if err != nil {
		return err
	}
	if dataOffset < 64 || indexOffset < dataOffset+8 {
		return errors.New("invalid bigWig offsets")
	}
	dataHdr, err := reader.read(dataOffset, 8)
	if err != nil {
		return err
	}
	indexHdr, err := reader.read(indexOffset, 48)
	if err != nil {
		return err
	}
	dataCount, err := uint64Val(dataHdr, 0)
	if err != nil || dataCount == 0 {
		return errors.New("invalid bigWig data header")
	}
	indexBlockSize := uint64(bo.Uint32(indexHdr[4:8]))
	indexItems, err := uint64Val(indexHdr, 8)
	if err != nil || bo.Uint32(indexHdr[0:4]) != 0x2468ace0 || indexBlockSize == 0 || indexItems == 0 {
		return errors.New("invalid bigWig index header")
	}
	root, err := reader.read(indexOffset+48, 4)
	if err != nil {
		return err
	}
	isLeaf := root[0]
	rootCount := uint64(bo.Uint16(root[2:4]))
	if (isLeaf != 0 && isLeaf != 1) || rootCount == 0 || rootCount > indexBlockSize {
		return errors.New("invalid bigWig index root")
	}
	entrySize := int64(24)
	if isLeaf == 1 {
		entrySize = 32
	}
	rootEntries, err := reader.read(indexOffset+52, int64(rootCount)*entrySize)
	if err != nil {
		return err
	}
	for off := 0; off < len(rootEntries); off += int(entrySize) {
		child, err := uint64Val(rootEntries, off+16)
		if err != nil {
			return err
		}
		length := int64(4)
		if isLeaf == 1 {
			length, err = uint64Val(rootEntries, off+24)
			if err != nil {
				return err
			}
		}
		if length <= 0 || (isLeaf == 1 && (child < dataOffset+8 || child+length > indexOffset)) {
			return errors.New("invalid bigWig index entry")
		}
		probeLen := length
		if probeLen > 4 {
			probeLen = 4
		}
		if _, err := reader.read(child, probeLen); err != nil {
			return err
		}
	}

	treeOffset, err := uint64Val(header, 8)
	if err != nil {
		return err
	}
	tree, err := reader.read(treeOffset, 32)
	if err != nil {
		return err
	}
	if bo.Uint32(tree[0:4]) != 0x78ca8c91 || bo.Uint32(tree[12:16]) != 8 {
		return errors.New("invalid chromosome tree")
	}
	keySize := int(bo.Uint32(tree[8:12]))
	if keySize == 0 || keySize > 1024 {
		return errors.New("invalid chromosome name size")
	}
	expectedCount, err := uint64Val(tree, 16)
	if err != nil {
		return err
	}

	pending := []int64{treeOffset + 32}
	visited := make(map[int64]struct{})
	var count int64
	var matchedCount int64
	for len(pending) > 0 {
		off := pending[len(pending)-1]
		pending = pending[:len(pending)-1]
		if _, dup := visited[off]; dup || len(visited) > 100_000 {
			return errors.New("invalid chromosome tree nodes")
		}
		visited[off] = struct{}{}
		node, err := reader.read(off, 4)
		if err != nil {
			return err
		}
		if node[0] != 0 && node[0] != 1 {
			return errors.New("invalid tree node")
		}
		nodeCount := int64(bo.Uint16(node[2:4]))
		stride := int64(keySize + 8)
		entries, err := reader.read(off+4, nodeCount*stride)
		if err != nil {
			return err
		}
		for start := 0; start < len(entries); start += int(stride) {
			if node[0] == 0 {
				childOff, err := uint64Val(entries, start+keySize)
				if err != nil {
					return err
				}
				pending = append(pending, childOff)
			} else {
				rawKey := entries[start : start+keySize]
				if nul := bytes.IndexByte(rawKey, 0); nul >= 0 {
					rawKey = rawKey[:nul]
				}
				if !utf8.Valid(rawKey) {
					return errors.New("invalid chromosome name")
				}
				name := string(rawKey)
				length := int64(bo.Uint32(entries[start+keySize+4 : start+keySize+8]))
				if allowAliases {
					var matches []string
					for _, alias := range ContigAliases(name) {
						if _, ok := reference[alias]; ok {
							matches = append(matches, alias)
						}
					}
					if len(matches) == 1 {
						if reference[matches[0]] != length {
							return &FileError{Code: "trackContigs"}
						}
						matchedCount++
					}
				} else {
					if err := checkTrackContigs([]string{name}, reference); err != nil {
						return err
					}
					if length != reference[name] {
						return &FileError{Code: "trackContigs"}
					}
				}
				count++
			}
		}
	}
	if count == 0 || count != expectedCount || (allowAliases && matchedCount == 0) {
		return errors.New("incomplete chromosome tree")
	}
	return nil
}
