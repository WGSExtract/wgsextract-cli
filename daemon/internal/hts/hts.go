package hts

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"hash/crc32"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

// Format identifies a sniffed HTS/bioinformatics file format.
type Format string

const (
	FormatUnknown Format = "unknown"
	FormatBAM     Format = "bam"
	FormatCRAM    Format = "cram"
	FormatVCF     Format = "vcf"
	FormatFASTQ   Format = "fastq"
)

// DefaultHeaderLimit matches core/artifact_facts.py (_HEADER_LIMIT = 64 MiB).
const DefaultHeaderLimit = 64 << 20

var (
	// ErrHeaderLimit indicates header parsing exceeded the configured byte budget.
	ErrHeaderLimit = errors.New("header read exceeded byte budget")
	// ErrUnrecognizedFormat indicates the file did not match BAM, CRAM, VCF, or FASTQ.
	ErrUnrecognizedFormat = errors.New("unrecognized HTS format")
	// ErrOnlineOnly indicates the file is an online-only cloud placeholder that
	// must not be opened or recalled without user consent.
	ErrOnlineOnly = errors.New("file is online-only")

	sniffHooksMu    sync.RWMutex
	checkOnlineOnly = dataless.IsOnlineOnlyPath
	openFileForRead = func(path string) (*os.File, error) {
		f, _, err := confined.OpenRegularReadOnlyNonBlocking(path)
		return f, err
	}
)

func setSniffHooksForTest(
	check func(ctx context.Context, path string) (bool, error),
	openFn func(path string) (*os.File, error),
) func() {
	sniffHooksMu.Lock()
	prevCheck := checkOnlineOnly
	prevOpen := openFileForRead
	if check != nil {
		checkOnlineOnly = check
	}
	if openFn != nil {
		openFileForRead = openFn
	}
	sniffHooksMu.Unlock()
	return func() {
		sniffHooksMu.Lock()
		checkOnlineOnly = prevCheck
		openFileForRead = prevOpen
		sniffHooksMu.Unlock()
	}
}

// HeaderInfo summarizes header facts extracted in pure Go with zero cgo / zero pysam.
type HeaderInfo struct {
	Format          Format           `json:"format"`
	Compressed      bool             `json:"compressed"`
	BGZF            bool             `json:"bgzf"`
	CRAMVersion     string           `json:"cramVersion,omitempty"`
	HeaderText      string           `json:"headerText,omitempty"`
	Contigs         map[string]int64 `json:"contigs,omitempty"`
	Samples         []string         `json:"samples,omitempty"`
	FASTQFirstRead  string           `json:"fastqFirstRead,omitempty"`
	FASTQReadLength int              `json:"fastqReadLength,omitempty"`
}

// SniffFile checks platform cloud-offline metadata before opening path without
// blocking on non-regular files (e.g. FIFOs), and sniffs its HTS format and header
// facts inside dataless.WithoutMaterialization so inspecting an online-only
// placeholder on Windows or macOS cannot trigger an unintended download.
func SniffFile(path string) (*HeaderInfo, error) {
	sniffHooksMu.RLock()
	checkFn := checkOnlineOnly
	openFn := openFileForRead
	sniffHooksMu.RUnlock()

	onlineOnly, err := checkFn(context.Background(), path)
	if err != nil {
		return nil, fmt.Errorf("check online-only status for %q: %w", path, err)
	}
	if onlineOnly {
		return nil, fmt.Errorf("%w: make %s available on this device first", ErrOnlineOnly, filepath.Base(path))
	}

	var info *HeaderInfo
	err = dataless.WithoutMaterialization(func() error {
		f, err := openFn(path)
		if err != nil {
			return err
		}
		defer f.Close()
		var sniffErr error
		info, sniffErr = SniffReader(f, DefaultHeaderLimit)
		return sniffErr
	})
	if err != nil {
		return nil, err
	}
	return info, nil
}

// SniffReader inspects a seekable stream and extracts header facts for BAM, CRAM, VCF, or FASTQ.
func SniffReader(rs io.ReadSeeker, limit int64) (*HeaderInfo, error) {
	if limit <= 0 {
		limit = DefaultHeaderLimit
	}
	if _, err := rs.Seek(0, io.SeekStart); err != nil {
		return nil, err
	}
	var magic [4]byte
	n, err := io.ReadFull(rs, magic[:])
	if err != nil && !errors.Is(err, io.EOF) && !errors.Is(err, io.ErrUnexpectedEOF) {
		return nil, err
	}
	if n < 2 {
		return nil, ErrUnrecognizedFormat
	}

	// 1. CRAM magic ("CRAM").
	if n >= 4 && bytes.Equal(magic[:4], []byte("CRAM")) {
		return parseCRAM(rs, limit)
	}

	// 2. Gzip / BGZF stream: could be BAM, VCF.gz, or FASTQ.gz.
	if magic[0] == 0x1f && magic[1] == 0x8b {
		return sniffGzip(rs, limit)
	}

	// 3. Plain text: VCF or FASTQ.
	if _, err := rs.Seek(0, io.SeekStart); err != nil {
		return nil, err
	}
	return sniffText(io.LimitReader(rs, limit+1), limit, false, false)
}

func rawBudget(limit int64) int64 {
	return limit + limit/8 + (1 << 20)
}

func isBGZFExtra(extra []byte) bool {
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

func sniffGzip(rs io.ReadSeeker, limit int64) (*HeaderInfo, error) {
	if _, err := rs.Seek(0, io.SeekStart); err != nil {
		return nil, err
	}
	gz, err := gzip.NewReader(io.LimitReader(rs, rawBudget(limit)))
	if err != nil {
		return nil, fmt.Errorf("gzip header: %w", err)
	}
	defer gz.Close()

	bgzf := isBGZFExtra(gz.Header.Extra)
	// Cap the decompressed stream before buffering so a gzipped text line
	// without newlines cannot allocate beyond the header byte budget.
	br := bufio.NewReader(io.LimitReader(gz, limit+1))
	peek, err := br.Peek(4)
	if err != nil && !errors.Is(err, io.EOF) {
		return nil, err
	}
	if len(peek) >= 4 && bytes.Equal(peek[:4], []byte("BAM\x01")) {
		return parseBAM(br, limit, bgzf)
	}
	return sniffText(br, limit, true, bgzf)
}

func parseBAM(r io.Reader, limit int64, bgzf bool) (*HeaderInfo, error) {
	textLimit := limit - 8
	if textLimit < 0 {
		return nil, ErrHeaderLimit
	}
	var magic [4]byte
	if _, err := io.ReadFull(r, magic[:]); err != nil {
		return nil, fmt.Errorf("read BAM magic: %w", err)
	}
	if !bytes.Equal(magic[:], []byte("BAM\x01")) {
		return nil, ErrUnrecognizedFormat
	}
	var lText int32
	if err := binary.Read(r, binary.LittleEndian, &lText); err != nil {
		return nil, fmt.Errorf("read BAM header length: %w", err)
	}
	if lText < 0 {
		return nil, fmt.Errorf("negative BAM header length %d", lText)
	}
	if int64(lText) > textLimit {
		return nil, ErrHeaderLimit
	}
	headerBytes := make([]byte, lText)
	if _, err := io.ReadFull(r, headerBytes); err != nil {
		return nil, fmt.Errorf("read BAM header text: %w", err)
	}
	text := strings.TrimRight(string(headerBytes), "\x00")
	contigs := parseSAMContigs(text)

	if len(contigs) == 0 {
		var err error
		text, err = appendBAMBinarySequences(r, text, textLimit-int64(lText))
		if err != nil {
			return nil, err
		}
		contigs = parseSAMContigs(text)
	}

	return &HeaderInfo{
		Format:     FormatBAM,
		Compressed: true,
		BGZF:       bgzf,
		HeaderText: text,
		Contigs:    contigs,
		Samples:    parseSAMSamples(text),
	}, nil
}

func appendBAMBinarySequences(r io.Reader, text string, remaining int64) (string, error) {
	if remaining < 4 {
		return "", ErrHeaderLimit
	}
	var nRef int32
	if err := binary.Read(r, binary.LittleEndian, &nRef); err != nil {
		return "", fmt.Errorf("read BAM n_ref: %w", err)
	}
	remaining -= 4
	if nRef < 0 {
		return "", fmt.Errorf("negative BAM n_ref %d", nRef)
	}
	if int64(nRef) > remaining/10 {
		return "", ErrHeaderLimit
	}
	var sb strings.Builder
	sb.WriteString(text)
	if nRef > 0 && text != "" && !strings.HasSuffix(text, "\n") {
		sb.WriteByte('\n')
	}
	for i := int32(0); i < nRef; i++ {
		if remaining < 10 {
			return "", ErrHeaderLimit
		}
		var nameLen int32
		if err := binary.Read(r, binary.LittleEndian, &nameLen); err != nil {
			return "", fmt.Errorf("read BAM ref name length: %w", err)
		}
		if nameLen < 2 {
			return "", fmt.Errorf("invalid BAM ref name length %d", nameLen)
		}
		if int64(nameLen) > remaining-8 {
			return "", ErrHeaderLimit
		}
		nameBuf := make([]byte, nameLen)
		if _, err := io.ReadFull(r, nameBuf); err != nil {
			return "", fmt.Errorf("read BAM ref name: %w", err)
		}
		if nameBuf[nameLen-1] != 0 {
			return "", fmt.Errorf("BAM ref name missing NUL terminator")
		}
		contig := string(nameBuf[:nameLen-1])
		var refLen int32
		if err := binary.Read(r, binary.LittleEndian, &refLen); err != nil {
			return "", fmt.Errorf("read BAM ref length: %w", err)
		}
		if contig == "" || strings.ContainsAny(contig, " \t\r\n") || refLen <= 0 {
			return "", fmt.Errorf("invalid BAM binary contig %q (len=%d)", contig, refLen)
		}
		fmt.Fprintf(&sb, "@SQ\tSN:%s\tLN:%d\n", contig, refLen)
		remaining -= int64(nameLen) + 8
	}
	return sb.String(), nil
}

// CRAM 2.x/3.x container 0 SAM header reader matching core/alignment/cram_header.py.
func parseCRAM(rs io.ReadSeeker, limit int64) (*HeaderInfo, error) {
	if _, err := rs.Seek(0, io.SeekStart); err != nil {
		return nil, err
	}
	var def [26]byte
	if _, err := io.ReadFull(rs, def[:]); err != nil {
		return nil, fmt.Errorf("truncated CRAM file definition: %w", err)
	}
	if !bytes.Equal(def[:4], []byte("CRAM")) {
		return nil, ErrUnrecognizedFormat
	}
	major, minor := def[4], def[5]
	if (major != 2 && major != 3) || (minor != 0 && minor != 1) {
		return nil, fmt.Errorf("unsupported CRAM version %d.%d", major, minor)
	}
	checksummed := major == 3

	containerStart, err := rs.Seek(0, io.SeekCurrent)
	if err != nil {
		return nil, err
	}
	var containerLen int32
	if err := binary.Read(rs, binary.LittleEndian, &containerLen); err != nil {
		return nil, fmt.Errorf("read CRAM container length: %w", err)
	}
	if containerLen <= 0 {
		return nil, fmt.Errorf("invalid CRAM container length %d", containerLen)
	}
	// reference ID, alignment start, alignment span
	for i := 0; i < 3; i++ {
		if _, err := readITF8(rs); err != nil {
			return nil, err
		}
	}
	numRecords, err := readITF8(rs)
	if err != nil {
		return nil, err
	}
	if numRecords != 0 {
		return nil, fmt.Errorf("expected 0 records in CRAM header container, got %d", numRecords)
	}
	if checksummed {
		if _, err := readLTF8(rs); err != nil {
			return nil, err
		}
	} else {
		if _, err := readITF8(rs); err != nil {
			return nil, err
		}
	}
	if _, err := readLTF8(rs); err != nil { // base count
		return nil, err
	}
	blocks, err := readITF8(rs)
	if err != nil {
		return nil, err
	}
	landmarks, err := readITF8(rs)
	if err != nil {
		return nil, err
	}
	maxLandmarks := int32(65536)
	if containerLen < maxLandmarks {
		maxLandmarks = containerLen
	}
	if blocks < 1 || landmarks < 0 || landmarks > maxLandmarks {
		return nil, fmt.Errorf("invalid CRAM header container blocks=%d landmarks=%d", blocks, landmarks)
	}
	for i := int32(0); i < landmarks; i++ {
		if _, err := readITF8(rs); err != nil {
			return nil, err
		}
	}
	if checksummed {
		if err := verifyCRAMCRC(rs, containerStart); err != nil {
			return nil, err
		}
	}

	blockStart, err := rs.Seek(0, io.SeekCurrent)
	if err != nil {
		return nil, err
	}
	var blockHdr [2]byte
	if _, err := io.ReadFull(rs, blockHdr[:]); err != nil {
		return nil, fmt.Errorf("read CRAM block header: %w", err)
	}
	method, contentType := blockHdr[0], blockHdr[1]
	contentID, err := readITF8(rs)
	if err != nil {
		return nil, err
	}
	if contentType != 0 || contentID != 0 || (method != 0 && method != 1) {
		return nil, fmt.Errorf("unexpected CRAM header block method=%d content=%d id=%d", method, contentType, contentID)
	}
	compSize, err := readITF8(rs)
	if err != nil {
		return nil, err
	}
	rawSize, err := readITF8(rs)
	if err != nil {
		return nil, err
	}
	curPos, err := rs.Seek(0, io.SeekCurrent)
	if err != nil {
		return nil, err
	}
	crcBytes := int64(0)
	if checksummed {
		crcBytes = 4
	}
	if compSize < 0 || int64(compSize) > limit || rawSize < 4 || int64(rawSize) > limit ||
		(curPos-blockStart)+int64(compSize)+crcBytes > int64(containerLen) {
		return nil, fmt.Errorf("invalid CRAM header block sizes comp=%d raw=%d containerLen=%d", compSize, rawSize, containerLen)
	}
	data := make([]byte, compSize)
	if _, err := io.ReadFull(rs, data); err != nil {
		return nil, fmt.Errorf("read CRAM header block data: %w", err)
	}
	if checksummed {
		if err := verifyCRAMCRC(rs, blockStart); err != nil {
			return nil, err
		}
	}
	if method == 1 {
		gz, err := gzip.NewReader(bytes.NewReader(data))
		if err != nil {
			return nil, fmt.Errorf("CRAM gzip header block: %w", err)
		}
		inflated, err := io.ReadAll(io.LimitReader(gz, int64(rawSize)+1))
		closeErr := gz.Close()
		if err != nil {
			return nil, fmt.Errorf("inflate CRAM header block: %w", err)
		}
		if closeErr != nil {
			return nil, fmt.Errorf("close CRAM header gzip: %w", closeErr)
		}
		data = inflated
	}
	if len(data) != int(rawSize) {
		return nil, fmt.Errorf("CRAM header block length mismatch: got %d want %d", len(data), rawSize)
	}
	textSize := int32(binary.LittleEndian.Uint32(data[:4]))
	if textSize <= 0 || int(textSize) > len(data)-4 {
		return nil, fmt.Errorf("invalid CRAM SAM header text size %d (raw=%d)", textSize, len(data))
	}
	text := strings.TrimRight(string(data[4:4+textSize]), "\x00")
	return &HeaderInfo{
		Format:      FormatCRAM,
		Compressed:  true,
		CRAMVersion: fmt.Sprintf("%d.%d", major, minor),
		HeaderText:  text,
		Contigs:     parseSAMContigs(text),
		Samples:     parseSAMSamples(text),
	}, nil
}

func readITF8(r io.Reader) (int32, error) {
	var b [1]byte
	if _, err := io.ReadFull(r, b[:]); err != nil {
		return 0, fmt.Errorf("truncated ITF8: %w", err)
	}
	first := uint32(b[0])
	var value uint32
	switch {
	case first < 0x80:
		value = first
	case first < 0xC0:
		var rest [1]byte
		if _, err := io.ReadFull(r, rest[:]); err != nil {
			return 0, fmt.Errorf("truncated ITF8(2): %w", err)
		}
		value = ((first & 0x3F) << 8) | uint32(rest[0])
	case first < 0xE0:
		var rest [2]byte
		if _, err := io.ReadFull(r, rest[:]); err != nil {
			return 0, fmt.Errorf("truncated ITF8(3): %w", err)
		}
		value = ((first & 0x1F) << 16) | (uint32(rest[0]) << 8) | uint32(rest[1])
	case first < 0xF0:
		var rest [3]byte
		if _, err := io.ReadFull(r, rest[:]); err != nil {
			return 0, fmt.Errorf("truncated ITF8(4): %w", err)
		}
		value = ((first & 0x0F) << 24) | (uint32(rest[0]) << 16) | (uint32(rest[1]) << 8) | uint32(rest[2])
	default:
		var rest [4]byte
		if _, err := io.ReadFull(r, rest[:]); err != nil {
			return 0, fmt.Errorf("truncated ITF8(5): %w", err)
		}
		value = ((first & 0x0F) << 28) |
			(uint32(rest[0]) << 20) |
			(uint32(rest[1]) << 12) |
			(uint32(rest[2]) << 4) |
			(uint32(rest[3]) & 0x0F)
	}
	return int32(value), nil
}

func readLTF8(r io.Reader) (int64, error) {
	var b [1]byte
	if _, err := io.ReadFull(r, b[:]); err != nil {
		return 0, fmt.Errorf("truncated LTF8: %w", err)
	}
	first := b[0]
	size := 0
	for size < 8 && (first&(0x80>>size)) != 0 {
		size++
	}
	var value uint64
	if size < 8 {
		value = uint64(first & (0xFF >> (size + 1)))
	}
	if size > 0 {
		buf := make([]byte, size)
		if _, err := io.ReadFull(r, buf); err != nil {
			return 0, fmt.Errorf("truncated LTF8(%d): %w", size+1, err)
		}
		for _, v := range buf {
			value = (value << 8) | uint64(v)
		}
	}
	return int64(value), nil
}

func verifyCRAMCRC(rs io.ReadSeeker, start int64) error {
	end, err := rs.Seek(0, io.SeekCurrent)
	if err != nil {
		return err
	}
	var expected uint32
	if err := binary.Read(rs, binary.LittleEndian, &expected); err != nil {
		return fmt.Errorf("read CRAM CRC32: %w", err)
	}
	if _, err := rs.Seek(start, io.SeekStart); err != nil {
		return err
	}
	h := crc32.NewIEEE()
	if _, err := io.CopyN(h, rs, end-start); err != nil {
		return fmt.Errorf("compute CRAM CRC32: %w", err)
	}
	if h.Sum32() != expected {
		return fmt.Errorf("invalid CRAM CRC32: got 0x%08x want 0x%08x", h.Sum32(), expected)
	}
	if _, err := rs.Seek(4, io.SeekCurrent); err != nil {
		return err
	}
	return nil
}

func sniffText(r io.Reader, limit int64, compressed, bgzf bool) (*HeaderInfo, error) {
	br, ok := r.(*bufio.Reader)
	if !ok {
		br = bufio.NewReader(r)
	}
	firstByte, err := br.Peek(1)
	if err != nil {
		return nil, ErrUnrecognizedFormat
	}
	switch firstByte[0] {
	case '#':
		return parseVCF(br, limit, compressed, bgzf)
	case '@':
		return parseFASTQ(br, limit, compressed, bgzf)
	default:
		return nil, ErrUnrecognizedFormat
	}
}

func parseVCF(br *bufio.Reader, limit int64, compressed, bgzf bool) (*HeaderInfo, error) {
	var sb strings.Builder
	var total int64
	var samples []string
	sawFileFormat := false
	sawChrom := false

	for {
		line, err := br.ReadString('\n')
		if err != nil && !errors.Is(err, io.EOF) {
			return nil, err
		}
		if line == "" && errors.Is(err, io.EOF) {
			break
		}
		total += int64(len(line))
		if total > limit {
			return nil, ErrHeaderLimit
		}
		if !strings.HasPrefix(line, "#") {
			break
		}
		sb.WriteString(line)
		if strings.HasPrefix(line, "##fileformat=VCF") {
			sawFileFormat = true
		}
		if strings.HasPrefix(line, "#CHROM") {
			sawChrom = true
			trimmed := strings.TrimRight(line, "\r\n")
			cols := strings.Split(trimmed, "\t")
			if len(cols) > 9 {
				samples = append(samples, cols[9:]...)
			}
			break
		}
		if errors.Is(err, io.EOF) {
			break
		}
	}
	if !sawFileFormat && !sawChrom {
		return nil, ErrUnrecognizedFormat
	}
	header := sb.String()
	return &HeaderInfo{
		Format:     FormatVCF,
		Compressed: compressed,
		BGZF:       bgzf,
		HeaderText: header,
		Contigs:    ParseVCFContigs(header),
		Samples:    samples,
	}, nil
}

func parseFASTQ(br *bufio.Reader, limit int64, compressed, bgzf bool) (*HeaderInfo, error) {
	var lines [4]string
	var total int64
	for i := 0; i < 4; i++ {
		line, err := br.ReadString('\n')
		if err != nil && !errors.Is(err, io.EOF) {
			return nil, err
		}
		if line == "" {
			return nil, ErrUnrecognizedFormat
		}
		total += int64(len(line))
		if total > limit {
			return nil, ErrHeaderLimit
		}
		lines[i] = strings.TrimRight(line, "\r\n")
	}
	if !strings.HasPrefix(lines[0], "@") || len(lines[0]) < 2 {
		return nil, ErrUnrecognizedFormat
	}
	if len(lines[1]) == 0 || !isValidSeqLine(lines[1]) {
		return nil, ErrUnrecognizedFormat
	}
	if !strings.HasPrefix(lines[2], "+") {
		return nil, ErrUnrecognizedFormat
	}
	if len(lines[3]) != len(lines[1]) || !isValidQualLine(lines[3]) {
		return nil, ErrUnrecognizedFormat
	}
	readID := strings.Fields(lines[0][1:])
	if len(readID) == 0 {
		return nil, ErrUnrecognizedFormat
	}
	firstRead := readID[0]
	return &HeaderInfo{
		Format:          FormatFASTQ,
		Compressed:      compressed,
		BGZF:            bgzf,
		FASTQFirstRead:  firstRead,
		FASTQReadLength: len(lines[1]),
	}, nil
}

func isValidSeqLine(s string) bool {
	for i := 0; i < len(s); i++ {
		switch s[i] {
		case 'A', 'C', 'G', 'T', 'U', 'N', 'R', 'Y', 'S', 'W', 'K', 'M', 'B', 'D', 'H', 'V',
			'a', 'c', 'g', 't', 'u', 'n', 'r', 'y', 's', 'w', 'k', 'm', 'b', 'd', 'h', 'v':
		default:
			return false
		}
	}
	return true
}

func isValidQualLine(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] < 0x21 || s[i] > 0x7e {
			return false
		}
	}
	return true
}

func parseSAMContigs(header string) map[string]int64 {
	contigs := make(map[string]int64)
	for _, line := range strings.Split(header, "\n") {
		line = strings.TrimRight(line, "\r")
		if !strings.HasPrefix(line, "@SQ\t") {
			continue
		}
		var name string
		var length int64
		for _, field := range strings.Split(line, "\t")[1:] {
			if after, ok := strings.CutPrefix(field, "SN:"); ok {
				name = after
			} else if after, ok := strings.CutPrefix(field, "LN:"); ok {
				if v, err := strconv.ParseInt(after, 10, 64); err == nil && v > 0 {
					length = v
				}
			}
		}
		if name != "" && length > 0 {
			contigs[name] = length
		}
	}
	if len(contigs) == 0 {
		return nil
	}
	return contigs
}

func parseSAMSamples(header string) []string {
	seen := make(map[string]struct{})
	for _, line := range strings.Split(header, "\n") {
		line = strings.TrimRight(line, "\r")
		if !strings.HasPrefix(line, "@RG\t") {
			continue
		}
		for _, field := range strings.Split(line, "\t")[1:] {
			if sm, ok := strings.CutPrefix(field, "SM:"); ok && strings.TrimSpace(sm) != "" {
				seen[sm] = struct{}{}
			}
		}
	}
	if len(seen) == 0 {
		return nil
	}
	out := make([]string, 0, len(seen))
	for sm := range seen {
		out = append(out, sm)
	}
	sort.Strings(out)
	return out
}

// ParseVCFContigs reads exact structured contig keys; absent lengths are zero.
func ParseVCFContigs(header string) map[string]int64 {
	contigs := make(map[string]int64)
	for _, line := range strings.Split(header, "\n") {
		line = strings.TrimRight(line, "\r")
		fields, ok := strings.CutPrefix(line, "##contig=<")
		if !ok || !strings.HasSuffix(fields, ">") {
			continue
		}
		fields = strings.TrimSuffix(fields, ">")
		var id string
		var length int64
		for _, part := range splitVCFContigFields(fields) {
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
		if id != "" {
			contigs[id] = length
		}
	}
	if len(contigs) == 0 {
		return nil
	}
	return contigs
}

// Commas inside quoted structured metadata are values, not field separators.
func splitVCFContigFields(fields string) []string {
	var result []string
	start := 0
	quoted, escaped := false, false
	for i, ch := range fields {
		if escaped {
			escaped = false
			continue
		}
		if quoted && ch == '\\' {
			escaped = true
			continue
		}
		if ch == '"' {
			quoted = !quoted
		}
		if ch == ',' && !quoted {
			result = append(result, fields[start:i])
			start = i + 1
		}
	}
	return append(result, fields[start:])
}
