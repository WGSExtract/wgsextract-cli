package viewer

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const tabixMetadataLimit int64 = 32 << 20 // 32 MiB

// TabixPreset selects the expected TBI/CSI header preset.
type TabixPreset string

const (
	TabixPresetBed     TabixPreset = "bed"
	TabixPresetVCF     TabixPreset = "vcf"
	TabixPresetRsidTab TabixPreset = "rsid-tab"
)

func matchesTabixPreset(aux []byte, preset TabixPreset) bool {
	if len(aux) < 28 {
		return false
	}
	format := int32(binary.LittleEndian.Uint32(aux[0:4]))
	colSeq := int32(binary.LittleEndian.Uint32(aux[4:8]))
	colBeg := int32(binary.LittleEndian.Uint32(aux[8:12]))
	colEnd := int32(binary.LittleEndian.Uint32(aux[12:16]))
	switch preset {
	case TabixPresetVCF:
		return format == 2 && colSeq == 1 && colBeg == 2 && colEnd == 0
	case TabixPresetRsidTab:
		return (format == 0 || format == 65536) && colSeq == 1 && colBeg == 2 && colEnd == 2
	default:
		return format == 65536 && colSeq == 1 && colBeg == 2 && colEnd == 3
	}
}

// TabixContigs walks and fully validates a bounded TBI or CSI index against dataSize and preset,
// returning the indexed sequence names. Matches tabixContigs in viewer-tabix-metadata.ts.
func TabixContigs(file string, dataSize int64, preset TabixPreset) ([]string, error) {
	vf, err := openLocalViewerFile(context.Background(), file, nil, false, false, nil)
	if err != nil {
		return nil, err
	}
	defer vf.Close()
	return TabixContigsFromFile(vf.file, vf.meta.Size, dataSize, preset)
}

// TabixContigsFromFile validates a TBI or CSI index directly from an already-verified regular file handle.
func TabixContigsFromFile(handle *os.File, size, dataSize int64, preset TabixPreset) ([]string, error) {
	if preset == "" {
		preset = TabixPresetBed
	}
	if handle == nil || size < 0 || size > tabixMetadataLimit {
		return nil, errors.New("oversized tabix metadata")
	}

	var data []byte
	var readErr error
	scopeErr := dataless.WithoutRecall(func() error {
		if _, err := handle.Seek(0, io.SeekStart); err != nil {
			readErr = err
			return nil
		}
		buf, rerr := io.ReadAll(io.LimitReader(handle, tabixMetadataLimit+1))
		if rerr != nil {
			readErr = errors.New("truncated tabix metadata")
			return nil
		}
		if int64(len(buf)) > tabixMetadataLimit {
			readErr = errors.New("oversized tabix metadata")
			return nil
		}
		data = buf
		return nil
	})
	if scopeErr != nil {
		return nil, scopeErr
	}
	if readErr != nil {
		return nil, readErr
	}
	if len(data) >= 2 && data[0] == 0x1f && data[1] == 0x8b {
		gz, err := gzip.NewReader(bytes.NewReader(data))
		if err != nil {
			return nil, fmt.Errorf("tabix gzip header: %w", err)
		}
		inflated, rerr := io.ReadAll(io.LimitReader(gz, tabixMetadataLimit+1))
		cerr := gz.Close()
		if rerr != nil {
			return nil, fmt.Errorf("inflate tabix: %w", rerr)
		}
		if cerr != nil {
			return nil, fmt.Errorf("close tabix gzip: %w", cerr)
		}
		if int64(len(inflated)) > tabixMetadataLimit {
			return nil, errors.New("oversized tabix metadata")
		}
		data = inflated
	}

	offset := 0
	take := func(length int) ([]byte, error) {
		if length < 0 || offset+length > len(data) {
			return nil, errors.New("truncated tabix structure")
		}
		res := data[offset : offset+length]
		offset += length
		return res, nil
	}
	readInt32 := func() (int, error) {
		b, err := take(4)
		if err != nil {
			return 0, err
		}
		return int(int32(binary.LittleEndian.Uint32(b))), nil
	}
	readCount := func(minBytes int) (int, error) {
		v, err := readInt32()
		if err != nil {
			return 0, err
		}
		if v < 0 || v > (len(data)-offset)/minBytes {
			return 0, errors.New("invalid tabix count")
		}
		return v, nil
	}
	checkVirtual := func(value uint64) error {
		if dataSize < 0 || (value>>16) >= uint64(dataSize) {
			return errors.New("tabix offset outside data")
		}
		return nil
	}

	magicBytes, err := take(4)
	if err != nil {
		return nil, err
	}
	magic := string(magicBytes)
	csi := magic == "CSI\x01"
	if !csi && magic != "TBI\x01" {
		return nil, errors.New("not tabix")
	}

	var references int
	depth := 5
	var aux []byte
	if csi {
		minShift, err := readInt32()
		if err != nil {
			return nil, err
		}
		depth, err = readInt32()
		if err != nil {
			return nil, err
		}
		if minShift < 0 || depth < 0 || depth > 10 || minShift+3*depth > 53 {
			return nil, errors.New("invalid CSI bin geometry")
		}
		auxLen, err := readInt32()
		if err != nil {
			return nil, err
		}
		aux, err = take(auxLen)
		if err != nil {
			return nil, err
		}
	} else {
		references, err = readInt32()
		if err != nil {
			return nil, err
		}
		header, err := take(28)
		if err != nil {
			return nil, err
		}
		lNm := int(int32(binary.LittleEndian.Uint32(header[24:28])))
		namesBuf, err := take(lNm)
		if err != nil {
			return nil, err
		}
		aux = make([]byte, 28+len(namesBuf))
		copy(aux, header)
		copy(aux[28:], namesBuf)
	}

	if !matchesTabixPreset(aux, preset) {
		return nil, fmt.Errorf("unexpected tabix preset: expected %s", preset)
	}
	namesLen := int(int32(binary.LittleEndian.Uint32(aux[24:28])))
	if namesLen < 1 || 28+namesLen != len(aux) || aux[len(aux)-1] != 0 {
		return nil, errors.New("invalid tabix names")
	}
	if csi {
		references, err = readInt32()
		if err != nil {
			return nil, err
		}
	}
	minRefBytes := 8
	if csi {
		minRefBytes = 4
	}
	// Validate the declared reference count against both the remaining index structure
	// and the minimum 2 bytes per non-empty NUL-terminated name before allocating.
	if references <= 0 || references > (len(data)-offset)/minRefBytes || references > namesLen/2 {
		return nil, errors.New("invalid tabix references")
	}

	initCap := references
	if initCap > 4096 {
		initCap = 4096
	}
	names := make([]string, 0, initCap)
	nameSet := make(map[string]struct{}, initCap)
	rem := aux[28 : len(aux)-1]
	for {
		if len(names) >= references {
			return nil, errors.New("invalid tabix references")
		}
		idx := bytes.IndexByte(rem, 0)
		var rawName []byte
		var last bool
		if idx < 0 {
			rawName = rem
			last = true
		} else {
			rawName = rem[:idx]
			rem = rem[idx+1:]
		}
		if len(rawName) == 0 {
			return nil, errors.New("invalid tabix references")
		}
		name := string(rawName)
		if _, dup := nameSet[name]; dup {
			return nil, errors.New("invalid tabix references")
		}
		nameSet[name] = struct{}{}
		names = append(names, name)
		if last {
			break
		}
	}
	if len(names) != references {
		return nil, errors.New("invalid tabix references")
	}

	maximumBin := ((uint64(1) << uint(3*(depth+1))) - 1) / 7
	for ref := 0; ref < references; ref++ {
		minBinBytes := 8
		if csi {
			minBinBytes = 16
		}
		bins, err := readCount(minBinBytes)
		if err != nil {
			return nil, err
		}
		binCap := bins
		if binCap > 4096 {
			binCap = 4096
		}
		seen := make(map[uint64]struct{}, binCap)
		for i := 0; i < bins; i++ {
			binBytes, err := take(4)
			if err != nil {
				return nil, err
			}
			bin := uint64(binary.LittleEndian.Uint32(binBytes))
			if _, dup := seen[bin]; dup || bin > maximumBin+1 || bin == maximumBin {
				return nil, errors.New("invalid tabix bin")
			}
			seen[bin] = struct{}{}
			if csi {
				loff, err := take(8)
				if err != nil {
					return nil, err
				}
				if err := checkVirtual(binary.LittleEndian.Uint64(loff)); err != nil {
					return nil, err
				}
			}
			chunks, err := readCount(16)
			if err != nil {
				return nil, err
			}
			if bin == maximumBin+1 && chunks != 2 {
				return nil, errors.New("invalid tabix statistics")
			}
			for c := 0; c < chunks; c++ {
				entry, err := take(16)
				if err != nil {
					return nil, err
				}
				if bin == maximumBin+1 {
					continue // Pseudo-bin stores statistics, not data chunks.
				}
				start := binary.LittleEndian.Uint64(entry[0:8])
				end := binary.LittleEndian.Uint64(entry[8:16])
				if err := checkVirtual(start); err != nil {
					return nil, err
				}
				if err := checkVirtual(end); err != nil {
					return nil, err
				}
				if end < start {
					return nil, errors.New("reversed tabix chunk")
				}
			}
		}
		if !csi {
			intervals, err := readCount(8)
			if err != nil {
				return nil, err
			}
			for i := 0; i < intervals; i++ {
				iv, err := take(8)
				if err != nil {
					return nil, err
				}
				if err := checkVirtual(binary.LittleEndian.Uint64(iv)); err != nil {
					return nil, err
				}
			}
		}
	}
	trailing := len(data) - offset
	if trailing != 0 && trailing != 8 {
		return nil, errors.New("invalid tabix trailing data")
	}
	return names, nil
}
