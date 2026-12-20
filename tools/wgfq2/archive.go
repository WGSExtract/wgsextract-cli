package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"errors"
	"hash"
	"hash/crc32"
	"io"
)

// Version 3 added gapped predictions and the shift column. Restore still
// reads version 2, which has one column fewer and no gapped flags.
const magic = "WGFQ-X\x03"
const magicV2 = "WGFQ-X\x02"

var wrongReference = errors.New("missing or incorrect local FASTA reference")

func encode(inputs []io.Reader, dst io.Writer, ref *reference) error {
	if len(inputs) < 1 || len(inputs) > 2 {
		return errors.New("expected one or two FASTQ files")
	}
	header := append([]byte(magic), byte(len(inputs)), 0)
	if ref != nil {
		header[len(header)-1] = 1
		header = append(header, ref.id[:]...)
	}
	if _, err := dst.Write(header); err != nil {
		return err
	}
	var digests []hash.Hash
	sources := make([]io.Reader, len(inputs))
	for i, r := range inputs {
		h := sha256.New()
		digests = append(digests, h)
		sources[i] = io.TeeReader(r, h)
	}
	var z compressor
	err := readBatches(sources, func(batch *batch) error {
		payload, err := z.encodeBlock(batch, len(inputs), ref)
		if err != nil {
			return err
		}
		if len(payload) > maxPayload || len(payload) > maxEncodedBlock {
			return errors.New("encoded payload too large")
		}
		frame := le.AppendUint32(nil, uint32(len(payload)))
		frame = le.AppendUint32(frame, crc32.ChecksumIEEE(payload))
		if _, err := dst.Write(frame); err != nil {
			return err
		}
		_, err = dst.Write(payload)
		return err
	})
	if err != nil {
		return err
	}
	trailer := make([]byte, 8)
	for _, h := range digests {
		trailer = h.Sum(trailer)
	}
	_, err = dst.Write(trailer)
	return err
}

// readHeader returns the number of columns in each block directory.
func readHeader(src io.Reader, mates int, ref *reference) (int, error) {
	header := make([]byte, len(magic)+2)
	if _, err := io.ReadFull(src, header); err != nil {
		return 0, err
	}
	columns := nCols
	if string(header[:len(magic)]) == magicV2 {
		columns = v2Cols
	} else if string(header[:len(magic)]) != magic {
		return 0, corrupt
	}
	if mates < 1 || mates > 2 || int(header[len(magic)]) != mates {
		return 0, corrupt
	}
	switch header[len(magic)+1] {
	case 0:
		if ref != nil {
			return 0, errors.New("reference supplied for a standalone archive")
		}
	case 1:
		var id [32]byte
		if _, err := io.ReadFull(src, id[:]); err != nil {
			return 0, err
		}
		if ref == nil || ref.id != id {
			return 0, wrongReference
		}
	default:
		return 0, corrupt
	}
	return columns, nil
}

// Outputs are private staging files until the caller has checked this result.
func restoreBlocks(src io.Reader, dst []io.Writer, ref *reference, columns int) error {
	var hashes []hash.Hash
	var outputs []io.Writer
	for _, w := range dst {
		h := sha256.New()
		hashes = append(hashes, h)
		outputs = append(outputs, bufio.NewWriterSize(io.MultiWriter(w, h), 256<<10))
	}
	closed := false
	for {
		var frame [8]byte
		if _, err := io.ReadFull(src, frame[:]); err != nil {
			return err
		}
		n, crc := le.Uint32(frame[:]), le.Uint32(frame[4:])
		if n == 0 {
			if crc != 0 {
				return corrupt
			}
			break
		}
		if n > maxPayload || n > maxEncodedBlock || closed {
			return corrupt
		}
		payload := make([]byte, n)
		if _, err := io.ReadFull(src, payload); err != nil {
			return err
		}
		if crc32.ChecksumIEEE(payload) != crc {
			return errors.New("block CRC mismatch")
		}
		var r restoration
		if err := r.expand(payload, len(dst), ref, columns); err != nil {
			return err
		}
		var err error
		closed, err = r.write(outputs, ref)
		if err != nil {
			return err
		}
	}
	for i, w := range outputs {
		if err := w.(*bufio.Writer).Flush(); err != nil {
			return err
		}
		var digest [32]byte
		if _, err := io.ReadFull(src, digest[:]); err != nil {
			return err
		}
		if !bytes.Equal(digest[:], hashes[i].Sum(nil)) {
			return errors.New("FASTQ SHA-256 mismatch")
		}
	}
	var extra [1]byte
	if _, err := io.ReadFull(src, extra[:]); err != io.EOF {
		return corrupt
	}
	return nil
}
