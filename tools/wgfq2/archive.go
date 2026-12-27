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
)

// Version 3 added gapped predictions and the shift column. Restore still
// reads version 2, which has one column fewer and no gapped flags.
const magic = "WGFQ-X\x03"
const magicV2 = "WGFQ-X\x02"

var wrongReference = errors.New("missing or incorrect local FASTA reference")

// encode writes an archive and may close inputs on a block-pipeline failure.
// Any input Close must be safe concurrently with Read and return promptly.
// To release a blocked Read on cancellation, Close must also interrupt it;
// inputs without that behavior must make independent progress. Implementing
// io.Closer alone is not sufficient (for example, io.NopCloser does not
// interrupt Read). Output writes and reference reads are not interrupted.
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
	if err := encodeBlocks(sources, inputs, dst, ref); err != nil {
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
	placed  []placement
	payload []byte
	err     error
	done    chan struct{}
}

// pipelineStop records the first failure of a block pipeline and cancels
// the rest of it. done stops dispatch, workers and the ordered writer.
// On failure it calls Close on inputs implementing io.Closer, concurrently
// with any pending Read. Close must be safe in that case and return promptly.
// Cancellation releases a blocked Read only if Close interrupts it, as with
// io.PipeReader and pollable *os.File inputs. Other reads must make independent
// progress; satisfying io.Closer alone does not provide this guarantee.
// Output writes and reference reads are not interrupted.
type pipelineStop struct {
	once   sync.Once
	done   chan struct{}
	err    error
	inputs []io.Reader
}

func newPipelineStop(inputs ...io.Reader) *pipelineStop {
	return &pipelineStop{done: make(chan struct{}), inputs: inputs}
}

func (s *pipelineStop) fail(err error) {
	s.once.Do(func() {
		s.err = err
		close(s.done)
		for _, r := range s.inputs {
			if c, ok := r.(io.Closer); ok {
				c.Close()
			}
		}
	})
}

func (s *pipelineStop) stopped() bool {
	select {
	case <-s.done:
		return true
	default:
		return false
	}
}

// Blocks are independent, because every predictor resets at a block
// boundary, so GOMAXPROCS workers encode them concurrently and the frames
// are written in input order. Each worker has its own compressor and
// reference scratch; the archive bytes do not depend on the worker count.
// With a reference, blocks are first collected into groups of up to
// ref.groupBytes of FASTQ and placed together in one reference pass.
// sources are read on this goroutine; on failure, inputs implementing
// io.Closer are closed under the cancellation contract documented on encode.
func encodeBlocks(sources, inputs []io.Reader, dst io.Writer, ref *reference) error {
	stop := newPipelineStop(inputs...)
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
				if !stop.stopped() {
					job.payload, job.err = z.encodeBlock(job.batch, len(sources), search, job.placed)
					if job.err != nil {
						stop.fail(job.err)
					}
				}
				job.batch, job.placed = nil, nil
				close(job.done)
			}
		}()
	}
	// After a failure the writer drains the queue without waiting for
	// jobs, which may never have reached a worker.
	written := make(chan struct{})
	go func() {
		defer close(written)
		for job := range ordered {
			select {
			case <-job.done:
			case <-stop.done:
				continue
			}
			if job.err == nil && !stop.stopped() {
				if err := writeFrame(dst, job.payload); err != nil {
					stop.fail(err)
				}
			}
		}
	}()
	dispatch := func(b *batch, placed []placement) error {
		job := &encodeJob{batch: b, placed: placed, done: make(chan struct{})}
		select {
		case ordered <- job:
		case <-stop.done:
			return errEncodeStopped
		}
		select {
		case jobs <- job:
		case <-stop.done:
			return errEncodeStopped
		}
		return nil
	}
	var group readGroup
	flush := func() error {
		batches := group.batches
		group = readGroup{}
		placed, err := ref.locate(batches, stop.stopped)
		if err != nil {
			return err
		}
		for k, b := range batches {
			batches[k] = nil
			if err := dispatch(b, placed[k]); err != nil {
				return err
			}
		}
		return nil
	}
	err := readBatches(sources, func(b *batch) error {
		// readBatches reuses *b for the next block, so keep a copy.
		batch := *b
		if ref == nil {
			return dispatch(&batch, nil)
		}
		group.add(&batch)
		if group.full(ref.groupBytes) {
			return flush()
		}
		return nil
	})
	if err == nil && len(group.batches) != 0 {
		err = flush()
	}
	if err != nil {
		stop.fail(err)
	}
	close(jobs)
	close(ordered)
	wait.Wait()
	<-written
	return stop.err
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
// On a block-pipeline failure, src is closed if it implements io.Closer.
// Its Close must be safe concurrently with Read and return promptly. To
// release a blocked Read on cancellation, Close must also interrupt it;
// otherwise reads must make independent progress. io.Closer alone does not
// guarantee this (for example, io.NopCloser does not interrupt Read).
// Output writes and reference reads are not interrupted.
func restoreBlocks(src io.Reader, dst []io.Writer, ref *reference, columns int) error {
	var hashes []hash.Hash
	var outputs []io.Writer
	for _, w := range dst {
		h := sha256.New()
		hashes = append(hashes, h)
		outputs = append(outputs, bufio.NewWriterSize(io.MultiWriter(w, h), 256<<10))
	}
	stop := newPipelineStop(src)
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
				if !stop.stopped() {
					if job.err = job.restore(len(dst), search, columns); job.err != nil {
						stop.fail(job.err)
					}
				}
				job.payload = nil
				close(job.done)
			}
		}()
	}
	go func() {
		defer close(ordered)
		defer close(jobs)
		err := readFrames(src, func(payload []byte) bool {
			job := &decodeJob{payload: payload, done: make(chan struct{})}
			select {
			case ordered <- job:
			case <-stop.done:
				return false
			}
			select {
			case jobs <- job:
			case <-stop.done:
				return false
			}
			return true
		})
		if err != nil {
			stop.fail(err)
		}
	}()
	// After a failure, drain the queue without waiting for jobs, which may
	// never have reached a worker.
	closed := false
	for job := range ordered {
		select {
		case <-job.done:
		case <-stop.done:
			continue
		}
		if job.err != nil || stop.stopped() {
			continue
		}
		if closed {
			stop.fail(corrupt)
			continue
		}
		for m := range outputs {
			if _, err := outputs[m].Write(job.mates[m].Bytes()); err != nil {
				stop.fail(err)
				break
			}
		}
		closed = job.closed
	}
	wait.Wait()
	if stop.err != nil {
		return stop.err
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
