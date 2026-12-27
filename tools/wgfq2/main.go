// Command wgfq2 is a standalone, experimental lossless FASTQ codec. Its
// bitstream is not .wgfq v1; do not use it as the only copy of any data.
package main

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime/debug"
	"time"
)

// Stage beside each destination. Hard links fail rather than overwriting
// existing files; roll back earlier links if publication of a mate fails.
func stage(paths []string, write func([]io.Writer) error) error {
	files := make([]*os.File, len(paths))
	writers := make([]io.Writer, len(paths))
	for i, p := range paths {
		if _, err := os.Lstat(p); err == nil {
			return fmt.Errorf("output already exists: %s", p)
		} else if !os.IsNotExist(err) {
			return err
		}
		f, err := os.CreateTemp(filepath.Dir(p), ".wgfq2-*")
		if err != nil {
			return err
		}
		defer os.Remove(f.Name())
		defer f.Close()
		files[i] = f
		writers[i] = f
	}
	if err := write(writers); err != nil {
		return err
	}
	for _, f := range files {
		if err := f.Close(); err != nil {
			return err
		}
	}
	for i, f := range files {
		if err := os.Link(f.Name(), paths[i]); err != nil {
			for j := 0; j < i; j++ {
				err = errors.Join(err, os.Remove(paths[j]))
			}
			return err
		}
	}
	return nil
}

// gcHeadroom bounds the garbage allowed on top of a group of reads.
const gcHeadroom = 32 << 20

// A group of reads stays live through its reference pass, so the default
// GOGC of 100 would let garbage grow to the group's size again before a
// collection. The reads hold almost no pointers, so marking them is cheap
// and a lower percentage only collects the block buffers more often. On
// HG002, 15 percent instead of 100 cut the encode peak by a third at the
// same speed. Never raise the percentage or re-enable a disabled collector.
// GOGC is process wide, so only the command sets it, for one encode, and the
// returned function restores the previous percentage.
func paceCollections(liveBytes int) (restore func()) {
	want := max(1, min(100, gcHeadroom*100/max(1, liveBytes)))
	previous := debug.SetGCPercent(want)
	if previous < want {
		debug.SetGCPercent(previous)
		return func() {}
	}
	return func() { debug.SetGCPercent(previous) }
}

func run(args []string, refPath string, groupBytes int) error {
	if len(args) < 3 || len(args) > 4 || (args[0] != "encode" && args[0] != "decode") {
		return errors.New("usage: wgfq2 [-ref local.fa] encode|decode ARCHIVE R1.fastq [R2.fastq]")
	}
	encoding := args[0] == "encode"
	src, dst := args[1:2], args[2:]
	if encoding {
		src, dst = dst, src
	}
	inputs := make([]io.Reader, len(src))
	for i, p := range src {
		f, err := os.Open(p)
		if err != nil {
			return err
		}
		defer f.Close()
		inputs[i] = f
	}
	start := time.Now()
	ref, err := openReference(refPath)
	if err != nil {
		return err
	}
	if ref != nil {
		defer ref.file.Close()
		if encoding {
			ref.groupBytes = groupBytes
			defer paceCollections(groupBytes)()
		}
	}
	ready := time.Now()
	columns := nCols
	if !encoding {
		if columns, err = readHeader(inputs[0], len(dst), ref); err != nil {
			return err
		}
	}
	err = stage(dst, func(outputs []io.Writer) error {
		if encoding {
			return encode(inputs, outputs[0], ref)
		}
		return restoreBlocks(inputs[0], outputs, ref, columns)
	})
	if err == nil {
		fmt.Fprintf(os.Stderr, "reference_seconds=%.6f codec_seconds=%.6f\n", ready.Sub(start).Seconds(), time.Since(ready).Seconds())
	}
	return err
}

func main() {
	ref := flag.String("ref", "", "explicit local FASTA (required to restore a reference archive)")
	group := flag.Int("group", defaultGroup>>20, "MiB of FASTQ to place in one pass over the reference (encode only)")
	flag.Parse()
	if err := run(flag.Args(), *ref, *group<<20); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
