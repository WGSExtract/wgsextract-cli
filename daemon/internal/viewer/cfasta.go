package viewer

import (
	"bufio"
	"compress/gzip"
	"encoding/binary"
	"fmt"
	"io"
	"os"
	"sort"
	"strconv"
	"strings"
)

const (
	cfastaBaseModeMaxSpan int64 = 50_000
	cfastaSummaryBins     int   = 200
	cfastaSampleChunk     int64 = 64
	maxCfastaFaiBytes     int64 = 128 << 20
	maxCfastaGziEntries   int   = 8_000_000
)

// CfastaInsertion describes one insertion contig anchored at 1-based Pos.
type CfastaInsertion struct {
	Pos int64  `json:"pos"`
	Seq string `json:"seq"`
	A1  string `json:"a1"`
	A2  string `json:"a2"`
}

// CfastaBin summarizes a zoomed-out genomic interval.
type CfastaBin struct {
	Start    int64 `json:"start"`
	End      int64 `json:"end"`
	Called   int   `json:"called"`
	Uncalled int   `json:"uncalled"`
	Het      int   `json:"het"`
	Del      int   `json:"del"`
	Ins      int   `json:"ins"`
}

// CfastaSliceResponse is returned by GET /viewer-cfasta/{sessionID}/{fileID}.
type CfastaSliceResponse struct {
	Chr        string            `json:"chr"`
	Start      int64             `json:"start"`
	End        int64             `json:"end"`
	ContigLen  int64             `json:"contigLen"`
	Mode       string            `json:"mode"`
	Symbols    string            `json:"symbols,omitempty"`
	Insertions []CfastaInsertion `json:"insertions,omitempty"`
	Bins       []CfastaBin       `json:"bins,omitempty"`
}

type faiRecord struct {
	name      string
	length    int64
	offset    int64
	lineBases int64
	lineWidth int64
}

type bfaIndexEntry struct {
	name         string
	headerOffset int64
	seqOffset    int64
	length       int64
}

type gziEntry struct {
	compOffset   uint64
	uncompOffset uint64
}

type uncompressedReader interface {
	readAt(offset int64, length int64) ([]byte, error)
	totalSize() (int64, error)
}

type plainUncompressedReader struct {
	file *os.File
	size int64
}

func (p *plainUncompressedReader) readAt(offset int64, length int64) ([]byte, error) {
	if offset < 0 || length < 0 {
		return nil, fmt.Errorf("invalid read range")
	}
	if length == 0 {
		return nil, nil
	}
	if offset >= p.size {
		return nil, nil
	}
	if offset+length > p.size {
		length = p.size - offset
	}
	buf := make([]byte, length)
	n, err := p.file.ReadAt(buf, offset)
	if err != nil && err != io.EOF {
		return nil, err
	}
	return buf[:n], nil
}

func (p *plainUncompressedReader) totalSize() (int64, error) {
	return p.size, nil
}

type bgzfUncompressedReader struct {
	file    *os.File
	size    int64
	entries []gziEntry
}

func loadGziIndex(f *os.File) ([]gziEntry, error) {
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		return nil, err
	}
	var count uint64
	if err := binary.Read(f, binary.LittleEndian, &count); err != nil {
		return nil, fmt.Errorf("read gzi count: %w", err)
	}
	if count > uint64(maxCfastaGziEntries) {
		return nil, fmt.Errorf("gzi index too large (%d entries)", count)
	}
	entries := make([]gziEntry, 1, count+1)
	entries[0] = gziEntry{compOffset: 0, uncompOffset: 0}
	if count > 0 {
		raw := make([]byte, count*16)
		if _, err := io.ReadFull(f, raw); err != nil {
			return nil, fmt.Errorf("read gzi entries: %w", err)
		}
		for i := uint64(0); i < count; i++ {
			entries = append(entries, gziEntry{
				compOffset:   binary.LittleEndian.Uint64(raw[i*16 : i*16+8]),
				uncompOffset: binary.LittleEndian.Uint64(raw[i*16+8 : i*16+16]),
			})
		}
	}
	return entries, nil
}

func (b *bgzfUncompressedReader) readAt(offset int64, length int64) ([]byte, error) {
	if offset < 0 || length < 0 {
		return nil, fmt.Errorf("invalid bgzf read range")
	}
	if length == 0 {
		return nil, nil
	}
	uoff := uint64(offset)
	idx := sort.Search(len(b.entries), func(i int) bool {
		return b.entries[i].uncompOffset > uoff
	}) - 1
	if idx < 0 {
		idx = 0
	}
	entry := b.entries[idx]
	skip := int64(uoff - entry.uncompOffset)

	sr := io.NewSectionReader(b.file, int64(entry.compOffset), b.size-int64(entry.compOffset))
	gz, err := gzip.NewReader(sr)
	if err != nil {
		return nil, err
	}
	defer gz.Close()

	if skip > 0 {
		if _, err := io.CopyN(io.Discard, gz, skip); err != nil {
			if err == io.EOF {
				return nil, nil
			}
			return nil, err
		}
	}
	out := make([]byte, length)
	n, err := io.ReadFull(gz, out)
	if err != nil && err != io.EOF && err != io.ErrUnexpectedEOF {
		return nil, err
	}
	return out[:n], nil
}

func (b *bgzfUncompressedReader) totalSize() (int64, error) {
	if len(b.entries) == 0 {
		return 0, nil
	}
	last := b.entries[len(b.entries)-1]
	sr := io.NewSectionReader(b.file, int64(last.compOffset), b.size-int64(last.compOffset))
	gz, err := gzip.NewReader(sr)
	if err != nil {
		return 0, err
	}
	defer gz.Close()
	n, err := io.Copy(io.Discard, gz)
	if err != nil {
		return 0, err
	}
	return int64(last.uncompOffset) + n, nil
}

func parseFaiRecords(f *os.File) (map[string]faiRecord, error) {
	st, err := f.Stat()
	if err != nil {
		return nil, err
	}
	if st.Size() > maxCfastaFaiBytes {
		return nil, fmt.Errorf("fai index exceeds size limit")
	}
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		return nil, err
	}
	records := make(map[string]faiRecord, 64)
	scanner := bufio.NewScanner(f)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		fields := strings.Split(line, "\t")
		if len(fields) < 5 {
			continue
		}
		length, err1 := strconv.ParseInt(fields[1], 10, 64)
		offset, err2 := strconv.ParseInt(fields[2], 10, 64)
		lineBases, err3 := strconv.ParseInt(fields[3], 10, 64)
		lineWidth, err4 := strconv.ParseInt(fields[4], 10, 64)
		if err1 != nil || err2 != nil || err3 != nil || err4 != nil || length < 0 || offset < 0 || lineBases <= 0 || lineWidth < lineBases {
			continue
		}
		records[fields[0]] = faiRecord{
			name:      fields[0],
			length:    length,
			offset:    offset,
			lineBases: lineBases,
			lineWidth: lineWidth,
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}
	return records, nil
}

func resolveCfastaContigName[V any](m map[string]V, requested string) (string, bool) {
	if _, ok := m[requested]; ok {
		return requested, true
	}
	var candidates []string
	if strings.HasPrefix(requested, "chr") {
		bare := strings.TrimPrefix(requested, "chr")
		candidates = append(candidates, bare)
		if bare == "M" || bare == "MT" {
			candidates = append(candidates, "MT", "M", "chrMT", "chrM")
		}
	} else {
		candidates = append(candidates, "chr"+requested)
		if requested == "MT" || requested == "M" {
			candidates = append(candidates, "chrM", "chrMT", "M", "MT")
		}
	}
	for _, cand := range candidates {
		if _, ok := m[cand]; ok {
			return cand, true
		}
	}
	return "", false
}

func readFaiBases(r uncompressedReader, rec faiRecord, start, end int64) (string, error) {
	if start < 0 {
		start = 0
	}
	if end > rec.length {
		end = rec.length
	}
	if end <= start {
		return "", nil
	}
	startByte := rec.offset + (start/rec.lineBases)*rec.lineWidth + (start % rec.lineBases)
	lastPos := end - 1
	endByte := rec.offset + (lastPos/rec.lineBases)*rec.lineWidth + (lastPos % rec.lineBases) + 1
	raw, err := r.readAt(startByte, endByte-startByte)
	if err != nil {
		return "", err
	}
	out := make([]byte, 0, end-start)
	for _, b := range raw {
		if b != '\n' && b != '\r' {
			out = append(out, b)
		}
	}
	if int64(len(out)) != end-start {
		return "", fmt.Errorf("cFASTA sequence length mismatch: got %d, expected %d", len(out), end-start)
	}
	return string(out), nil
}

func readBfaBases(r uncompressedReader, offset, length int64) (string, error) {
	raw, err := r.readAt(offset, length)
	if err != nil {
		return "", err
	}
	if int64(len(raw)) != length {
		return "", fmt.Errorf("BFA sequence length mismatch: got %d, expected %d", len(raw), length)
	}
	buf := make([]byte, len(raw))
	for i, b := range raw {
		buf[i] = decodeBfaByteToASCII(b)
	}
	return string(buf), nil
}

func decodeBfaByteToASCII(b byte) byte {
	isLower := (b & 0x80) != 0
	isIel := (b & 0x40) != 0
	btype := b & 0x30
	if isIel {
		var ch byte = 'N'
		switch btype {
		case 0x00:
			ch = 'I'
		case 0x10:
			ch = 'L'
		case 0x20:
			ch = 'E'
		}
		if isLower && ch >= 'A' && ch <= 'Z' {
			return ch + 32
		}
		return ch
	}
	if btype == 0x30 {
		if isLower {
			return '='
		}
		return '-'
	}
	if btype == 0x10 {
		return 'N'
	}
	if btype == 0x20 {
		left := (b >> 2) & 0x03
		ch := ("BDHV")[left]
		if isLower {
			return ch + 32
		}
		return ch
	}
	left := (b >> 2) & 0x03
	right := b & 0x03
	if left > right {
		left, right = right, left
	}
	var ch byte = 'N'
	switch (left << 2) | right {
	case 0x00:
		ch = 'A'
	case 0x05:
		ch = 'C'
	case 0x0A:
		ch = 'G'
	case 0x0F:
		ch = 'T'
	case 0x01:
		ch = 'M'
	case 0x02:
		ch = 'R'
	case 0x03:
		ch = 'W'
	case 0x06:
		ch = 'S'
	case 0x07:
		ch = 'Y'
	case 0x0B:
		ch = 'K'
	}
	if isLower && ch >= 'A' && ch <= 'Z' {
		return ch + 32
	}
	return ch
}

type bfaFooterReader struct {
	source      uncompressedReader
	offset, end int64
}

func (r *bfaFooterReader) Read(p []byte) (int, error) {
	if r.offset >= r.end {
		return 0, io.EOF
	}
	chunk, err := r.source.readAt(r.offset, min(int64(len(p)), r.end-r.offset))
	if len(chunk) == 0 && err == nil {
		return 0, io.ErrUnexpectedEOF
	}
	r.offset += int64(len(chunk))
	return copy(p, chunk), err
}

func readBfaFooter(r uncompressedReader) (map[string]bfaIndexEntry, error) {
	size, err := r.totalSize()
	if err != nil {
		return nil, err
	}
	if size < 12 {
		return nil, fmt.Errorf("bfa file too small")
	}
	tail, err := r.readAt(size-12, 12)
	if err != nil || len(tail) < 12 {
		return nil, fmt.Errorf("read bfa footer tail: %w", err)
	}
	if string(tail[8:12]) != "BFAI" {
		return nil, fmt.Errorf("missing BFAI footer")
	}
	footerStart := int64(binary.LittleEndian.Uint64(tail[0:8]))
	if footerStart < 0 || footerStart >= size-12 {
		return nil, fmt.Errorf("invalid BFAI footer offset")
	}
	br := bufio.NewReaderSize(&bfaFooterReader{r, footerStart, size - 12}, 64<<10)
	var nContigs uint32
	if err := binary.Read(br, binary.LittleEndian, &nContigs); err != nil {
		return nil, err
	}
	const minRecordBytes = 2 + 3*8 // name length and three uint64 fields
	if int64(nContigs) > (size-12-footerStart-4)/minRecordBytes {
		return nil, fmt.Errorf("invalid BFAI contig count")
	}
	entries := make(map[string]bfaIndexEntry)
	for i := uint32(0); i < nContigs; i++ {
		var nameLen uint16
		if err := binary.Read(br, binary.LittleEndian, &nameLen); err != nil {
			return nil, err
		}
		nameBuf := make([]byte, nameLen)
		if _, err := io.ReadFull(br, nameBuf); err != nil {
			return nil, err
		}
		var hOff, sOff, length uint64
		if err := binary.Read(br, binary.LittleEndian, &hOff); err != nil {
			return nil, err
		}
		if err := binary.Read(br, binary.LittleEndian, &sOff); err != nil {
			return nil, err
		}
		if err := binary.Read(br, binary.LittleEndian, &length); err != nil {
			return nil, err
		}
		name := string(nameBuf)
		entries[name] = bfaIndexEntry{
			name:         name,
			headerOffset: int64(hOff),
			seqOffset:    int64(sOff),
			length:       int64(length),
		}
	}
	return entries, nil
}

func isInsertionAnchorChar(ch byte) bool {
	if ch == '=' {
		return true
	}
	switch ch {
	case 'a', 'c', 'g', 't', 'r', 'y', 's', 'w', 'k', 'm', 'b', 'd', 'h', 'v':
		return true
	}
	return false
}

func decodeConsensusPairASCII(ch byte) (byte, byte) {
	if ch == '=' {
		ch = '-'
	} else if ch >= 'a' && ch <= 'z' {
		ch -= 32
	}
	switch ch {
	case 'A':
		return 'A', 'A'
	case 'C':
		return 'C', 'C'
	case 'G':
		return 'G', 'G'
	case 'T':
		return 'T', 'T'
	case 'R':
		return 'A', 'G'
	case 'Y':
		return 'C', 'T'
	case 'S':
		return 'C', 'G'
	case 'W':
		return 'A', 'T'
	case 'K':
		return 'G', 'T'
	case 'M':
		return 'A', 'C'
	case 'B':
		return 'A', '-'
	case 'D':
		return 'C', '-'
	case 'H':
		return 'G', '-'
	case 'V':
		return 'T', '-'
	case '-':
		return '-', '-'
	default:
		return 'N', 'N'
	}
}

func decodeInsertionSeqASCII(seq string) (string, string) {
	var h1, h2 strings.Builder
	for i := 0; i < len(seq); i++ {
		a1, a2 := decodeConsensusPairASCII(seq[i])
		if a1 != '-' && a1 != 'N' {
			h1.WriteByte(a1)
		}
		if a2 != '-' && a2 != 'N' {
			h2.WriteByte(a2)
		}
	}
	return h1.String(), h2.String()
}

func classifySymbolForBin(ch byte, bin *CfastaBin) {
	if isInsertionAnchorChar(ch) {
		bin.Ins++
	}
	u := ch
	if u == '=' {
		u = '-'
	} else if u >= 'a' && u <= 'z' {
		u -= 32
	}
	switch u {
	case 'N':
		bin.Uncalled++
	case 'A', 'C', 'G', 'T':
		bin.Called++
	case 'R', 'Y', 'S', 'W', 'K', 'M':
		bin.Called++
		bin.Het++
	case 'B', 'D', 'H', 'V':
		bin.Called++
		bin.Het++
		bin.Del++
	case '-':
		bin.Called++
		bin.Del++
	default:
		bin.Uncalled++
	}
}

func buildCfastaBins(start, end int64, fetch func(s, e int64) (string, error)) ([]CfastaBin, error) {
	span := end - start
	nBins := cfastaSummaryBins
	if span < int64(nBins) {
		nBins = int(span)
	}
	if nBins <= 0 {
		return nil, nil
	}
	bins := make([]CfastaBin, 0, nBins)
	for i := 0; i < nBins; i++ {
		bStart := start + (span*int64(i))/int64(nBins)
		bEnd := start + (span*int64(i+1))/int64(nBins)
		if bEnd <= bStart {
			continue
		}
		var bin CfastaBin
		bin.Start = bStart
		bin.End = bEnd
		sampleLen := bEnd - bStart
		if sampleLen > cfastaSampleChunk {
			sampleLen = cfastaSampleChunk
		}
		sampleMid := bStart + (bEnd-bStart-sampleLen)/2
		seq, err := fetch(sampleMid, sampleMid+sampleLen)
		if err != nil {
			return nil, err
		}
		for j := 0; j < len(seq); j++ {
			classifySymbolForBin(seq[j], &bin)
		}
		bins = append(bins, bin)
	}
	return bins, nil
}

// ReadCfastaSlice reads a genomic window from a .cfa, .cfa.gz, .bfa, or .bfa.gz file.
// start is 0-based inclusive, end is 0-based exclusive.
func ReadCfastaSlice(
	dataFile *os.File,
	dataSize int64,
	faiFile *os.File,
	gziFile *os.File,
	fileName string,
	chr string,
	start, end int64,
) (*CfastaSliceResponse, error) {
	lower := strings.ToLower(fileName)
	isGz := strings.HasSuffix(lower, ".gz") || strings.HasSuffix(lower, ".bgz")
	isBfa := strings.HasSuffix(lower, ".bfa") || strings.HasSuffix(lower, ".bfa.gz") || strings.HasSuffix(lower, ".bfa.bgz")

	var reader uncompressedReader
	if isGz {
		if gziFile == nil {
			return nil, fmt.Errorf("missing .gzi index for compressed cFASTA")
		}
		entries, err := loadGziIndex(gziFile)
		if err != nil {
			return nil, err
		}
		reader = &bgzfUncompressedReader{file: dataFile, size: dataSize, entries: entries}
	} else {
		reader = &plainUncompressedReader{file: dataFile, size: dataSize}
	}

	if isBfa {
		index, err := readBfaFooter(reader)
		if err != nil {
			return nil, err
		}
		resolvedChr, ok := resolveCfastaContigName(index, chr)
		if !ok {
			return &CfastaSliceResponse{Chr: chr, Start: start, End: end, Mode: "bases"}, nil
		}
		entry := index[resolvedChr]
		if start < 0 {
			start = 0
		}
		if end > entry.length {
			end = entry.length
		}
		if end <= start {
			return &CfastaSliceResponse{Chr: resolvedChr, Start: start, End: start, ContigLen: entry.length, Mode: "bases"}, nil
		}
		fetchASCII := func(s, e int64) (string, error) {
			return readBfaBases(reader, entry.seqOffset+s, e-s)
		}
		if end-start > cfastaBaseModeMaxSpan {
			bins, berr := buildCfastaBins(start, end, fetchASCII)
			if berr != nil {
				return nil, berr
			}
			return &CfastaSliceResponse{
				Chr:       resolvedChr,
				Start:     start,
				End:       end,
				ContigLen: entry.length,
				Mode:      "bins",
				Bins:      bins,
			}, nil
		}
		symbols, serr := fetchASCII(start, end)
		if serr != nil {
			return nil, serr
		}
		var insertions []CfastaInsertion
		for i := 0; i < len(symbols); i++ {
			if !isInsertionAnchorChar(symbols[i]) {
				continue
			}
			pos1 := start + int64(i) + 1
			insKey := fmt.Sprintf("%s_%d", resolvedChr, pos1)
			if insEntry, found := index[insKey]; found && insEntry.length > 0 && insEntry.length <= 1_000_000 {
				insSeq, err := readBfaBases(reader, insEntry.seqOffset, insEntry.length)
				if err != nil {
					return nil, fmt.Errorf("read BFA insertion %s: %w", insKey, err)
				}
				a1, a2 := decodeInsertionSeqASCII(insSeq)
				insertions = append(insertions, CfastaInsertion{Pos: pos1, Seq: insSeq, A1: a1, A2: a2})
			}
		}
		return &CfastaSliceResponse{
			Chr:        resolvedChr,
			Start:      start,
			End:        end,
			ContigLen:  entry.length,
			Mode:       "bases",
			Symbols:    symbols,
			Insertions: insertions,
		}, nil
	}

	// Plain or BGZF .cfa using .fai index
	if faiFile == nil {
		return nil, fmt.Errorf("missing .fai index for cFASTA")
	}
	faiMap, err := parseFaiRecords(faiFile)
	if err != nil {
		return nil, err
	}
	resolvedChr, ok := resolveCfastaContigName(faiMap, chr)
	if !ok {
		return &CfastaSliceResponse{Chr: chr, Start: start, End: end, Mode: "bases"}, nil
	}
	rec := faiMap[resolvedChr]
	if start < 0 {
		start = 0
	}
	if end > rec.length {
		end = rec.length
	}
	if end <= start {
		return &CfastaSliceResponse{Chr: resolvedChr, Start: start, End: start, ContigLen: rec.length, Mode: "bases"}, nil
	}
	fetchASCII := func(s, e int64) (string, error) {
		return readFaiBases(reader, rec, s, e)
	}
	if end-start > cfastaBaseModeMaxSpan {
		bins, berr := buildCfastaBins(start, end, fetchASCII)
		if berr != nil {
			return nil, berr
		}
		return &CfastaSliceResponse{
			Chr:       resolvedChr,
			Start:     start,
			End:       end,
			ContigLen: rec.length,
			Mode:      "bins",
			Bins:      bins,
		}, nil
	}
	symbols, serr := fetchASCII(start, end)
	if serr != nil {
		return nil, serr
	}
	var insertions []CfastaInsertion
	for i := 0; i < len(symbols); i++ {
		if !isInsertionAnchorChar(symbols[i]) {
			continue
		}
		pos1 := start + int64(i) + 1
		insKey := fmt.Sprintf("%s_%d", resolvedChr, pos1)
		if insRec, found := faiMap[insKey]; found && insRec.length > 0 && insRec.length <= 1_000_000 {
			insSeq, err := readFaiBases(reader, insRec, 0, insRec.length)
			if err != nil {
				return nil, fmt.Errorf("read cFASTA insertion %s: %w", insKey, err)
			}
			a1, a2 := decodeInsertionSeqASCII(insSeq)
			insertions = append(insertions, CfastaInsertion{Pos: pos1, Seq: insSeq, A1: a1, A2: a2})
		}
	}
	return &CfastaSliceResponse{
		Chr:        resolvedChr,
		Start:      start,
		End:        end,
		ContigLen:  rec.length,
		Mode:       "bases",
		Symbols:    symbols,
		Insertions: insertions,
	}, nil
}
