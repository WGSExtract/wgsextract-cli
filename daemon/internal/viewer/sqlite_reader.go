package viewer

import (
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	sqliteHeaderMagic     = "SQLite format 3\x00"
	maxSQLiteDepth        = 32
	maxSQLiteBudgetPages  = 10_000
	maxSQLiteBudgetBytes  = 16 << 20 // 16 MiB aggregate decoded payload cap across a scan
	maxSQLiteOverflow     = 256
	maxSQLitePayload      = 1 << 20 // 1 MiB cap per record
	maxSQLiteRecordCols   = 64      // hard upper bound on record header column count
	maxSQLiteChromEntries = 65_536
	maxSQLiteChromNameLen = 256
	maxSQLiteMetaValLen   = 64
)

type sqliteBudget struct {
	pages    int
	bytes    int64
	maxPages int
	maxBytes int64
}

func newSQLiteBudget() *sqliteBudget {
	return &sqliteBudget{
		maxPages: maxSQLiteBudgetPages,
		maxBytes: maxSQLiteBudgetBytes,
	}
}

func (b *sqliteBudget) chargePage() error {
	if b == nil {
		return nil
	}
	limit := b.maxPages
	if limit <= 0 {
		limit = maxSQLiteBudgetPages
	}
	b.pages++
	if b.pages > limit {
		return errors.New("sqlite page budget exceeded")
	}
	return nil
}

func (b *sqliteBudget) chargeBytes(n int64) error {
	if b == nil {
		return nil
	}
	limit := b.maxBytes
	if limit <= 0 {
		limit = maxSQLiteBudgetBytes
	}
	if n < 0 || b.bytes+n > limit {
		return errors.New("sqlite decoded byte budget exceeded")
	}
	b.bytes += n
	return nil
}

type sqliteValueKind int

const (
	sqliteNull sqliteValueKind = iota
	sqliteInt
	sqliteFloat
	sqliteText
	sqliteBlob
)

type sqliteValue struct {
	kind  sqliteValueKind
	i     int64
	f     float64
	s     string
	bytes []byte
}

type sqliteRow struct {
	hasRowID bool
	rowID    int64
	cols     []sqliteValue
}

type sqliteDB struct {
	file       *os.File
	fileSize   int64
	pageSize   int64
	usableSize int64
	pageCount  uint32
}

func openSQLiteReadOnly(canonicalPath string) (*sqliteDB, error) {
	var f *os.File
	var meta confined.FileMeta
	err := dataless.WithoutMaterialization(func() error {
		handle, m, oerr := confined.OpenRegularInDirNoFollow(filepath.Dir(canonicalPath), filepath.Base(canonicalPath), false)
		if oerr != nil {
			return oerr
		}
		f = handle
		meta = m
		return nil
	})
	if err != nil {
		return nil, err
	}
	db, err := openSQLiteFromHandle(f, meta)
	if err != nil {
		_ = f.Close()
		return nil, err
	}
	return db, nil
}

// openSQLiteFromHandle parses the SQLite3 header from an already-verified regular file handle.
// On success, sqliteDB takes ownership of f (caller closes db). On error, caller owns f.
func openSQLiteFromHandle(f *os.File, meta confined.FileMeta) (*sqliteDB, error) {
	if f == nil || !meta.IsRegular || meta.Size < 100 {
		return nil, errors.New("invalid sqlite file")
	}

	var hdr [100]byte
	var hdrErr error
	scopeErr := dataless.WithoutRecall(func() error {
		_, hdrErr = f.ReadAt(hdr[:], 0)
		return nil
	})
	if scopeErr != nil {
		return nil, scopeErr
	}
	if hdrErr != nil {
		return nil, hdrErr
	}
	if !bytes.Equal(hdr[:16], []byte(sqliteHeaderMagic)) {
		return nil, errors.New("not a sqlite3 database")
	}
	rawPageSize := binary.BigEndian.Uint16(hdr[16:18])
	var pageSize int64
	if rawPageSize == 1 {
		pageSize = 65536
	} else {
		pageSize = int64(rawPageSize)
	}
	if pageSize < 512 || pageSize > 65536 || (pageSize&(pageSize-1)) != 0 {
		return nil, errors.New("invalid sqlite page size")
	}
	reserved := int64(hdr[20])
	usableSize := pageSize - reserved
	if usableSize < 480 {
		return nil, errors.New("invalid sqlite usable page size")
	}
	pageCount := binary.BigEndian.Uint32(hdr[28:32])
	if pageCount == 0 {
		pageCount = uint32(meta.Size / pageSize)
	}
	if pageCount == 0 || int64(pageCount)*pageSize > meta.Size {
		// Some SQLite files have a header count matching file size; cap safely to file size.
		if uint32(meta.Size/pageSize) == 0 {
			return nil, errors.New("truncated sqlite database")
		}
		pageCount = uint32(meta.Size / pageSize)
	}

	return &sqliteDB{
		file:       f,
		fileSize:   meta.Size,
		pageSize:   pageSize,
		usableSize: usableSize,
		pageCount:  pageCount,
	}, nil
}

func (db *sqliteDB) Close() error {
	if db == nil || db.file == nil {
		return nil
	}
	return db.file.Close()
}

func (db *sqliteDB) readPage(pageNum uint32, budget *sqliteBudget) ([]byte, error) {
	if err := budget.chargePage(); err != nil {
		return nil, err
	}
	if pageNum == 0 || pageNum > db.pageCount {
		return nil, fmt.Errorf("sqlite page %d out of range (1..%d)", pageNum, db.pageCount)
	}
	offset := int64(pageNum-1) * db.pageSize
	if offset+db.pageSize > db.fileSize {
		return nil, errors.New("sqlite page exceeds file size")
	}
	buf := make([]byte, db.pageSize)
	var n int
	var err error
	scopeErr := dataless.WithoutRecall(func() error {
		n, err = db.file.ReadAt(buf, offset)
		return nil
	})
	if scopeErr != nil {
		return nil, scopeErr
	}
	if err != nil && (!errors.Is(err, io.EOF) || int64(n) != db.pageSize) {
		return nil, err
	}
	if int64(n) != db.pageSize {
		return nil, errors.New("short sqlite page read")
	}
	return buf, nil
}

func (db *sqliteDB) tableRootPages(budget *sqliteBudget) (map[string]uint32, error) {
	roots := make(map[string]uint32)
	err := db.scanBTree(1, 0, budget, 4, func(row sqliteRow) (bool, error) {
		if len(row.cols) < 4 {
			return true, nil
		}
		if row.cols[0].kind == sqliteText && row.cols[0].s == "table" &&
			row.cols[1].kind == sqliteText && row.cols[3].kind == sqliteInt && row.cols[3].i > 0 {
			switch row.cols[1].s {
			case "meta", "chroms", "rsids":
				roots[row.cols[1].s] = uint32(row.cols[3].i)
			}
		}
		return true, nil
	})
	if err != nil {
		return nil, err
	}
	return roots, nil
}

// scanBTree visits rows in a table or index (WITHOUT ROWID) B-tree in key order,
// charging all B-tree and overflow page reads and decoded payload bytes against budget,
// and decoding at most maxCols columns per record. Returning false from visit stops cleanly.
func (db *sqliteDB) scanBTree(pageNum uint32, depth int, budget *sqliteBudget, maxCols int, visit func(sqliteRow) (bool, error)) error {
	if depth > maxSQLiteDepth {
		return errors.New("sqlite btree depth limit exceeded")
	}
	page, err := db.readPage(pageNum, budget)
	if err != nil {
		return err
	}
	hdrOff := 0
	if pageNum == 1 {
		hdrOff = 100
	}
	if hdrOff+8 > len(page) {
		return errors.New("truncated sqlite page header")
	}
	pageType := page[hdrOff]
	cellCount := int(binary.BigEndian.Uint16(page[hdrOff+3 : hdrOff+5]))
	isInterior := pageType == 0x02 || pageType == 0x05
	isLeaf := pageType == 0x0a || pageType == 0x0d
	if !isInterior && !isLeaf {
		return fmt.Errorf("unexpected sqlite page type 0x%02x", pageType)
	}
	ptrStart := hdrOff + 8
	var rightChild uint32
	if isInterior {
		if hdrOff+12 > len(page) {
			return errors.New("truncated sqlite interior header")
		}
		rightChild = binary.BigEndian.Uint32(page[hdrOff+8 : hdrOff+12])
		ptrStart = hdrOff + 12
	}
	if ptrStart+cellCount*2 > int(db.usableSize) {
		return errors.New("invalid sqlite cell pointer array")
	}

	for i := 0; i < cellCount; i++ {
		cellOff := int(binary.BigEndian.Uint16(page[ptrStart+i*2 : ptrStart+i*2+2]))
		if cellOff < ptrStart+cellCount*2 || cellOff >= int(db.usableSize) {
			return errors.New("invalid sqlite cell offset")
		}
		switch pageType {
		case 0x05: // interior table
			if cellOff+4 > int(db.usableSize) {
				return errors.New("truncated sqlite interior table cell")
			}
			leftChild := binary.BigEndian.Uint32(page[cellOff : cellOff+4])
			if err := db.scanBTree(leftChild, depth+1, budget, maxCols, visit); err != nil {
				return err
			}
		case 0x02: // interior index (WITHOUT ROWID)
			if cellOff+4 > int(db.usableSize) {
				return errors.New("truncated sqlite interior index cell")
			}
			leftChild := binary.BigEndian.Uint32(page[cellOff : cellOff+4])
			if err := db.scanBTree(leftChild, depth+1, budget, maxCols, visit); err != nil {
				return err
			}
			payload, err := db.readCellPayload(page, cellOff+4, false, budget)
			if err != nil {
				return err
			}
			cols, err := decodeSQLiteRecord(payload, maxCols)
			if err != nil {
				return err
			}
			cont, err := visit(sqliteRow{cols: cols})
			if err != nil {
				return err
			}
			if !cont {
				return errStopScan
			}
		case 0x0d: // leaf table
			payloadSize, n1, ok := readSQLiteVarint(page[cellOff:db.usableSize])
			if !ok || payloadSize < 0 {
				return errors.New("invalid sqlite table leaf payload size")
			}
			rowID, n2, ok := readSQLiteVarint(page[cellOff+n1 : db.usableSize])
			if !ok {
				return errors.New("invalid sqlite table leaf rowid")
			}
			payload, err := db.extractPayload(page, cellOff+n1+n2, payloadSize, true, budget)
			if err != nil {
				return err
			}
			cols, err := decodeSQLiteRecord(payload, maxCols)
			if err != nil {
				return err
			}
			cont, err := visit(sqliteRow{hasRowID: true, rowID: rowID, cols: cols})
			if err != nil {
				return err
			}
			if !cont {
				return errStopScan
			}
		case 0x0a: // leaf index (WITHOUT ROWID)
			payload, err := db.readCellPayload(page, cellOff, false, budget)
			if err != nil {
				return err
			}
			cols, err := decodeSQLiteRecord(payload, maxCols)
			if err != nil {
				return err
			}
			cont, err := visit(sqliteRow{cols: cols})
			if err != nil {
				return err
			}
			if !cont {
				return errStopScan
			}
		}
	}
	if isInterior {
		if err := db.scanBTree(rightChild, depth+1, budget, maxCols, visit); err != nil {
			return err
		}
	}
	return nil
}

var errStopScan = errors.New("stop scan")

// lookupRowID performs an O(log N) B-tree descent on a rowid table B-tree for targetRowID.
func (db *sqliteDB) lookupRowID(rootPage uint32, targetRowID int64, budget *sqliteBudget, maxCols int) (*sqliteRow, error) {
	pageNum := rootPage
	for depth := 0; depth <= maxSQLiteDepth; depth++ {
		page, err := db.readPage(pageNum, budget)
		if err != nil {
			return nil, err
		}
		hdrOff := 0
		if pageNum == 1 {
			hdrOff = 100
		}
		if hdrOff+8 > len(page) {
			return nil, errors.New("truncated sqlite page header")
		}
		pageType := page[hdrOff]
		cellCount := int(binary.BigEndian.Uint16(page[hdrOff+3 : hdrOff+5]))
		switch pageType {
		case 0x05: // interior table B-tree
			if hdrOff+12 > len(page) {
				return nil, errors.New("truncated sqlite interior header")
			}
			rightChild := binary.BigEndian.Uint32(page[hdrOff+8 : hdrOff+12])
			ptrStart := hdrOff + 12
			if ptrStart+cellCount*2 > int(db.usableSize) {
				return nil, errors.New("invalid sqlite cell pointers")
			}
			// Binary search for the first key >= targetRowID.
			lo, hi := 0, cellCount
			for lo < hi {
				mid := (lo + hi) / 2
				cellOff := int(binary.BigEndian.Uint16(page[ptrStart+mid*2 : ptrStart+mid*2+2]))
				if cellOff < ptrStart+cellCount*2 || cellOff+4 >= int(db.usableSize) {
					return nil, errors.New("invalid sqlite interior cell offset")
				}
				key, _, ok := readSQLiteVarint(page[cellOff+4 : db.usableSize])
				if !ok {
					return nil, errors.New("invalid sqlite interior key")
				}
				if targetRowID <= key {
					hi = mid
				} else {
					lo = mid + 1
				}
			}
			if lo < cellCount {
				cellOff := int(binary.BigEndian.Uint16(page[ptrStart+lo*2 : ptrStart+lo*2+2]))
				pageNum = binary.BigEndian.Uint32(page[cellOff : cellOff+4])
			} else {
				pageNum = rightChild
			}

		case 0x0d: // leaf table B-tree
			ptrStart := hdrOff + 8
			if ptrStart+cellCount*2 > int(db.usableSize) {
				return nil, errors.New("invalid sqlite leaf cell pointers")
			}
			lo, hi := 0, cellCount-1
			for lo <= hi {
				mid := (lo + hi) / 2
				cellOff := int(binary.BigEndian.Uint16(page[ptrStart+mid*2 : ptrStart+mid*2+2]))
				if cellOff < ptrStart+cellCount*2 || cellOff >= int(db.usableSize) {
					return nil, errors.New("invalid sqlite leaf cell offset")
				}
				payloadSize, n1, ok := readSQLiteVarint(page[cellOff:db.usableSize])
				if !ok || payloadSize < 0 {
					return nil, errors.New("invalid sqlite leaf payload size")
				}
				rowID, n2, ok := readSQLiteVarint(page[cellOff+n1 : db.usableSize])
				if !ok {
					return nil, errors.New("invalid sqlite leaf rowid")
				}
				if targetRowID == rowID {
					payload, err := db.extractPayload(page, cellOff+n1+n2, payloadSize, true, budget)
					if err != nil {
						return nil, err
					}
					cols, err := decodeSQLiteRecord(payload, maxCols)
					if err != nil {
						return nil, err
					}
					return &sqliteRow{hasRowID: true, rowID: rowID, cols: cols}, nil
				}
				if targetRowID < rowID {
					hi = mid - 1
				} else {
					lo = mid + 1
				}
			}
			return nil, nil

		default:
			return nil, fmt.Errorf("unexpected sqlite table page type 0x%02x", pageType)
		}
	}
	return nil, errors.New("sqlite lookup depth limit exceeded")
}

func (db *sqliteDB) readCellPayload(page []byte, offset int, isTableLeaf bool, budget *sqliteBudget) ([]byte, error) {
	payloadSize, n, ok := readSQLiteVarint(page[offset:db.usableSize])
	if !ok || payloadSize < 0 {
		return nil, errors.New("invalid sqlite payload size")
	}
	return db.extractPayload(page, offset+n, payloadSize, isTableLeaf, budget)
}

func (db *sqliteDB) extractPayload(page []byte, start int, payloadSize int64, isTableLeaf bool, budget *sqliteBudget) ([]byte, error) {
	if payloadSize < 0 || payloadSize > maxSQLitePayload {
		return nil, errors.New("sqlite payload size out of bounds")
	}
	if err := budget.chargeBytes(payloadSize); err != nil {
		return nil, err
	}
	u := db.usableSize
	var maxLocal int64
	if isTableLeaf {
		maxLocal = u - 35
	} else {
		maxLocal = ((u - 12) * 64 / 255) - 23
	}
	minLocal := ((u - 12) * 32 / 255) - 23

	if payloadSize <= maxLocal {
		end := start + int(payloadSize)
		if end > int(u) {
			return nil, errors.New("truncated sqlite inline payload")
		}
		out := make([]byte, payloadSize)
		copy(out, page[start:end])
		return out, nil
	}

	k := minLocal + ((payloadSize - minLocal) % (u - 4))
	localSize := k
	if k > maxLocal {
		localSize = minLocal
	}
	if start+int(localSize)+4 > int(u) {
		return nil, errors.New("truncated sqlite overflow cell")
	}

	out := make([]byte, 0, payloadSize)
	out = append(out, page[start:start+int(localSize)]...)
	nextPage := binary.BigEndian.Uint32(page[start+int(localSize) : start+int(localSize)+4])

	remaining := payloadSize - localSize
	for hops := 0; remaining > 0; hops++ {
		if hops >= maxSQLiteOverflow || nextPage == 0 {
			return nil, errors.New("corrupt sqlite overflow chain")
		}
		ovPage, err := db.readPage(nextPage, budget)
		if err != nil {
			return nil, err
		}
		nextPage = binary.BigEndian.Uint32(ovPage[0:4])
		take := u - 4
		if remaining < take {
			take = remaining
		}
		out = append(out, ovPage[4:4+take]...)
		remaining -= take
	}
	return out, nil
}

func readSQLiteVarint(b []byte) (int64, int, bool) {
	if len(b) == 0 {
		return 0, 0, false
	}
	var v uint64
	for i := 0; i < 8 && i < len(b); i++ {
		v = (v << 7) | uint64(b[i]&0x7f)
		if b[i]&0x80 == 0 {
			return int64(v), i + 1, true
		}
	}
	if len(b) < 9 {
		return 0, 0, false
	}
	v = (v << 8) | uint64(b[8])
	return int64(v), 9, true
}

func decodeSQLiteRecord(payload []byte, maxCols int) ([]sqliteValue, error) {
	if maxCols <= 0 || maxCols > maxSQLiteRecordCols {
		maxCols = maxSQLiteRecordCols
	}
	hdrSize, n, ok := readSQLiteVarint(payload)
	if !ok || hdrSize < int64(n) || hdrSize > int64(len(payload)) {
		return nil, errors.New("invalid sqlite record header")
	}
	serialTypes := make([]int64, 0, maxCols)
	pos := n
	totalCols := 0
	for int64(pos) < hdrSize {
		totalCols++
		if totalCols > maxSQLiteRecordCols {
			return nil, errors.New("sqlite record column limit exceeded")
		}
		st, sn, sok := readSQLiteVarint(payload[pos:hdrSize])
		if !sok || st < 0 {
			return nil, errors.New("invalid sqlite serial type")
		}
		if len(serialTypes) < maxCols {
			serialTypes = append(serialTypes, st)
		}
		pos += sn
	}
	if int64(pos) != hdrSize {
		return nil, errors.New("misaligned sqlite record header")
	}

	valPos := int(hdrSize)
	cols := make([]sqliteValue, len(serialTypes))
	for i, st := range serialTypes {
		switch {
		case st == 0:
			cols[i] = sqliteValue{kind: sqliteNull}
		case st == 1:
			if valPos+1 > len(payload) {
				return nil, errors.New("truncated int8")
			}
			cols[i] = sqliteValue{kind: sqliteInt, i: int64(int8(payload[valPos]))}
			valPos++
		case st == 2:
			if valPos+2 > len(payload) {
				return nil, errors.New("truncated int16")
			}
			cols[i] = sqliteValue{kind: sqliteInt, i: int64(int16(binary.BigEndian.Uint16(payload[valPos : valPos+2])))}
			valPos += 2
		case st == 3:
			if valPos+3 > len(payload) {
				return nil, errors.New("truncated int24")
			}
			u := (uint32(payload[valPos]) << 16) | (uint32(payload[valPos+1]) << 8) | uint32(payload[valPos+2])
			if u&0x800000 != 0 {
				u |= 0xff000000
			}
			cols[i] = sqliteValue{kind: sqliteInt, i: int64(int32(u))}
			valPos += 3
		case st == 4:
			if valPos+4 > len(payload) {
				return nil, errors.New("truncated int32")
			}
			cols[i] = sqliteValue{kind: sqliteInt, i: int64(int32(binary.BigEndian.Uint32(payload[valPos : valPos+4])))}
			valPos += 4
		case st == 5:
			if valPos+6 > len(payload) {
				return nil, errors.New("truncated int48")
			}
			var u uint64
			for j := 0; j < 6; j++ {
				u = (u << 8) | uint64(payload[valPos+j])
			}
			if u&0x800000000000 != 0 {
				u |= 0xffff000000000000
			}
			cols[i] = sqliteValue{kind: sqliteInt, i: int64(u)}
			valPos += 6
		case st == 6:
			if valPos+8 > len(payload) {
				return nil, errors.New("truncated int64")
			}
			cols[i] = sqliteValue{kind: sqliteInt, i: int64(binary.BigEndian.Uint64(payload[valPos : valPos+8]))}
			valPos += 8
		case st == 7:
			if valPos+8 > len(payload) {
				return nil, errors.New("truncated float64")
			}
			cols[i] = sqliteValue{kind: sqliteFloat, f: math.Float64frombits(binary.BigEndian.Uint64(payload[valPos : valPos+8]))}
			valPos += 8
		case st == 8:
			cols[i] = sqliteValue{kind: sqliteInt, i: 0}
		case st == 9:
			cols[i] = sqliteValue{kind: sqliteInt, i: 1}
		case st >= 12 && st%2 == 0:
			nBytes := int((st - 12) / 2)
			if valPos+nBytes > len(payload) {
				return nil, errors.New("truncated blob")
			}
			cp := make([]byte, nBytes)
			copy(cp, payload[valPos:valPos+nBytes])
			cols[i] = sqliteValue{kind: sqliteBlob, bytes: cp}
			valPos += nBytes
		case st >= 13 && st%2 == 1:
			nBytes := int((st - 13) / 2)
			if valPos+nBytes > len(payload) {
				return nil, errors.New("truncated text")
			}
			cols[i] = sqliteValue{kind: sqliteText, s: string(payload[valPos : valPos+nBytes])}
			valPos += nBytes
		default:
			return nil, fmt.Errorf("unsupported sqlite serial type %d", st)
		}
	}
	return cols, nil
}
