package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"errors"
	"hash"
	"hash/crc32"
	"io"
	"runtime"
	"sync"
	"sync/atomic"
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
	if err := encodeBlocks(sources, dst, ref); err != nil {
		return err
	}
	trailer := make([]byte, 8)
	for _, h := range digests {
		trailer = h.Sum(trailer)
	}
	_, err := dst.Write(trailer)
	return err
}

// A block in flight: its payload is ready once done is closed.
type encodeJob struct {
	batch   *batch
	payload []byte
	err     error
	done    chan struct{}
}

// Blocks are independent, because every predictor resets at a block
// boundary, so GOMAXPROCS workers encode them concurrently and the frames
// are written in input order. Each worker has its own compressor and
// reference scratch; the archive bytes do not depend on the worker count.
func encodeBlocks(sources []io.Reader, dst io.Writer, ref *reference) error {
	workers := max(1, runtime.GOMAXPROCS(0))
	jobs := make(chan *encodeJob)
	ordered := make(chan *encodeJob, workers)
	var wait sync.WaitGroup
	for range workers {
		wait.Add(1)
		go func() {
			defer wait.Done()
			var z compressor
			search := ref.fork()
			for job := range jobs {
				job.payload, job.err = z.encodeBlock(job.batch, len(sources), search)
				job.batch = nil
				close(job.done)
			}
		}()
	}
	// The writer keeps draining after a failure so that no sender blocks.
	written := make(chan error, 1)
	var failed atomic.Bool
	go func() {
		var first error
		for job := range ordered {
			<-job.done
			err := job.err
			if err == nil && first == nil {
				err = writeFrame(dst, job.payload)
			}
			if err != nil && first == nil {
				first = err
				failed.Store(true)
			}
		}
		written <- first
	}()
	err := readBatches(sources, func(b *batch) error {
		if failed.Load() {
			return errEncodeStopped
		}
		// readBatches reuses *b for the next block, so keep a copy.
		batch := *b
		job := &encodeJob{batch: &batch, done: make(chan struct{})}
		ordered <- job
		jobs <- job
		return nil
	})
	close(jobs)
	close(ordered)
	wait.Wait()
	first := <-written
	if first != nil {
		return first
	}
	return err
}

// readFrames passes each checked block payload to next until the zero
// terminator frame, or until next returns false.
func readFrames(src io.Reader, next func([]byte) bool) error {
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
			return nil
		}
		if n > maxPayload || n > maxEncodedBlock {
			return corrupt
		}
		payload := make([]byte, n)
		if _, err := io.ReadFull(src, payload); err != nil {
			return err
		}
		if crc32.ChecksumIEEE(payload) != crc {
			return errors.New("block CRC mismatch")
		}
		if !next(payload) {
			return nil
		}
	}
}

func (job *decodeJob) restore(mates int, ref *reference, columns int) error {
	var r restoration
	if err := r.expand(job.payload, mates, ref, columns); err != nil {
		return err
	}
	outputs := make([]io.Writer, mates)
	for m := range outputs {
		job.mates[m].Grow(r.size / mates)
		outputs[m] = &job.mates[m]
	}
	var err error
	job.closed, err = r.write(outputs, ref)
	return err
}

var errEncodeStopped = errors.New("encoding stopped")

func writeFrame(dst io.Writer, payload []byte) error {
	if len(payload) > maxPayload || len(payload) > maxEncodedBlock {
		return errors.New("encoded payload too large")
	}
	frame := le.AppendUint32(nil, uint32(len(payload)))
	frame = le.AppendUint32(frame, crc32.ChecksumIEEE(payload))
	if _, err := dst.Write(frame); err != nil {
		return err
	}
	_, err := dst.Write(payload)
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

// A block in flight: its restored mates are ready once done is closed.
type decodeJob struct {
	payload []byte
	mates   [2]bytes.Buffer
	closed  bool
	err     error
	done    chan struct{}
}

// Outputs are private staging files until the caller has checked this result.
// GOMAXPROCS workers restore blocks concurrently; this goroutine writes and
// hashes them in archive order and reads the frames on another goroutine.
func restoreBlocks(src io.Reader, dst []io.Writer, ref *reference, columns int) error {
	var hashes []hash.Hash
	var outputs []io.Writer
	for _, w := range dst {
		h := sha256.New()
		hashes = append(hashes, h)
		outputs = append(outputs, bufio.NewWriterSize(io.MultiWriter(w, h), 256<<10))
	}
	workers := max(1, runtime.GOMAXPROCS(0))
	jobs := make(chan *decodeJob)
	ordered := make(chan *decodeJob, workers)
	var wait sync.WaitGroup
	for range workers {
		wait.Add(1)
		go func() {
			defer wait.Done()
			search := ref.fork()
			for job := range jobs {
				job.err = job.restore(len(dst), search, columns)
				job.payload = nil
				close(job.done)
			}
		}()
	}
	var stopped atomic.Bool
	var readErr error
	go func() {
		defer close(ordered)
		defer close(jobs)
		readErr = readFrames(src, func(payload []byte) bool {
			job := &decodeJob{payload: payload, done: make(chan struct{})}
			ordered <- job
			jobs <- job
			return !stopped.Load()
		})
	}()
	var first error
	closed := false
	for job := range ordered {
		<-job.done
		if first != nil {
			continue
		}
		first = job.err
		if first == nil && closed {
			first = corrupt
		}
		for m := range outputs {
			if first == nil {
				_, first = outputs[m].Write(job.mates[m].Bytes())
			}
		}
		closed = job.closed
		if first != nil {
			stopped.Store(true)
		}
	}
	wait.Wait()
	if first != nil {
		return first
	}
	if readErr != nil {
		return readErr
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
