package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"testing/iotest"
)

func fasta(t testing.TB, data string) string {
	t.Helper()
	p := filepath.Join(t.TempDir(), "ref.fa")
	if err := os.WriteFile(p, []byte(data), 0600); err != nil {
		t.Fatal(err)
	}
	return p
}

func testRef(t testing.TB, data string, index bool) *reference {
	t.Helper()
	r, err := openReference(fasta(t, data), index)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { r.file.Close() })
	return r
}

func TestReferenceIdentity(t *testing.T) {
	a := testRef(t, ">a first\nACGT\nC\n>b\nGT\n", false)
	b := testRef(t, ">a\r\nAC\r\nGT\r\nC\r\n>b\r\nGT", false)
	if hex.EncodeToString(a.id[:]) != "dd0ce7041d76fc5b25186e487f851ef55593f0e77da74387ee3b6650144362e2" {
		t.Fatal("canonical reference digest changed")
	}
	if a.id != b.id {
		t.Fatal("identity changed with wrapping")
	}
	for _, s := range []string{">x\nACGTC\n>b\nGT", ">a\nACGTc\n>b\nGT", ">b\nGT\n>a\nACGTC", ">a\nACGT\n>b\nCGT"} {
		if a.id == testRef(t, s, false).id {
			t.Fatal("wrong reference accepted")
		}
	}
	buf := make([]byte, 4)
	if err := b.copyAt(buf, 1); err != nil || string(buf) != "CGTC" {
		t.Fatalf("%s: %v", buf, err)
	}
	if b.copyAt(buf, 2) != errCoordinate {
		t.Fatal("crossed contig boundary")
	}
}

// Names can each be nearly maxLine long and there can be 2^20 contigs, so
// verification must not hold every name until the identity is assembled.
func TestReferenceNamesBoundedMemory(t *testing.T) {
	defer runtime.GOMAXPROCS(runtime.GOMAXPROCS(2))
	const contigs, nameLength = 128, 512 << 10
	path := filepath.Join(t.TempDir(), "names.fa")
	f, err := os.Create(path)
	if err != nil {
		t.Fatal(err)
	}
	w := bufio.NewWriter(f)
	name := bytes.Repeat([]byte("n"), nameLength)
	for i := range contigs {
		name[0] = byte('a' + i%26)
		name[1] = byte('a' + i/26)
		w.WriteString(">")
		w.Write(name)
		w.WriteString(" description\nACGT\n")
	}
	if err := errors.Join(w.Flush(), f.Close()); err != nil {
		t.Fatal(err)
	}
	var before, after runtime.MemStats
	runtime.ReadMemStats(&before)
	r, err := openReference(path, false)
	runtime.ReadMemStats(&after)
	if err != nil {
		t.Fatal(err)
	}
	defer r.file.Close()
	// The line buffer and one read buffer per worker are fixed; names are
	// contigs*nameLength = 64 MiB.
	if alloc := after.TotalAlloc - before.TotalAlloc; alloc > maxLine+16<<20 {
		t.Fatalf("allocated %d MiB to verify %d MiB of names", alloc>>20, contigs*nameLength>>20)
	}
	// The identity still hashes each full name, recomputed here directly.
	want := sha256.New()
	want.Write([]byte("WGFQ2-FASTA\x01"))
	bases := sha256.Sum256([]byte("ACGT"))
	for i := range contigs {
		name[0] = byte('a' + i%26)
		name[1] = byte('a' + i/26)
		want.Write(binary.LittleEndian.AppendUint32(nil, nameLength))
		want.Write(name)
		want.Write(binary.LittleEndian.AppendUint32(nil, 4))
		want.Write(bases[:])
	}
	if !bytes.Equal(want.Sum(nil), r.id[:]) {
		t.Fatal("identity changed")
	}
}

// Contig digests and blocks run on GOMAXPROCS workers. The reference ID
// and every archive byte must not depend on that count.
func TestDeterministicAcrossWorkers(t *testing.T) {
	rng := rand.New(rand.NewPCG(14, 3))
	var fa strings.Builder
	var mates [2]strings.Builder
	for c := range 40 {
		contig := make([]byte, 1500+37*c)
		for i := range contig {
			contig[i] = "ACGT"[rng.IntN(4)]
		}
		fmt.Fprintf(&fa, ">c%d desc\n", c)
		for i := 0; i < len(contig); i += 61 {
			fmt.Fprintf(&fa, "%s\n", contig[i:min(i+61, len(contig))])
		}
		for range 10 {
			start := rng.IntN(len(contig) - 400)
			r1 := bytes.Clone(contig[start : start+120])
			r2 := append(bytes.Clone(contig[start+250:start+300]), contig[start+303:start+373]...)
			reverseComplement(r2)
			r1[rng.IntN(120)] = 'N'
			for m, seq := range [][]byte{r1, r2} {
				fmt.Fprintf(&mates[m], "@c%d:%d/%d\n%s\n+\n%s\n", c, start, m+1, seq, strings.Repeat("F", len(seq)))
			}
		}
	}
	path := fasta(t, fa.String())
	// Blocks are encoded concurrently too: two blocks of short reads.
	var short strings.Builder
	for i := range maxRecords + 7 {
		fmt.Fprintf(&short, "@s%d\n%s\n+\nI\n", i, "ACGT"[i%4:i%4+1])
	}
	defer runtime.GOMAXPROCS(runtime.GOMAXPROCS(0))
	var id [32]byte
	var want, wantBlocks []byte
	for _, procs := range []int{1, 2, 4} {
		runtime.GOMAXPROCS(procs)
		ref, err := openReference(path, true)
		if err != nil {
			t.Fatal(err)
		}
		data := archive(t, ref, mates[0].String(), mates[1].String())
		ref.file.Close()
		blocks := archive(t, nil, short.String())
		if want == nil {
			id, want, wantBlocks = ref.id, data, blocks
			continue
		}
		if ref.id != id || !bytes.Equal(data, want) || !bytes.Equal(blocks, wantBlocks) {
			t.Fatalf("GOMAXPROCS=%d: reference ID %x, %d and %d archive bytes; want %x, %d and %d", procs, ref.id, len(data), len(blocks), id, len(want), len(wantBlocks))
		}
	}
	roundTrip(t, wantBlocks, nil, short.String())
	frame := want[len(magic)+2+32:]
	if b, _, _, err := parseBlock(frame[8:8+le.Uint32(frame)], 2, testRef(t, fa.String(), false), nCols); err != nil || b.opts&mappedBases == 0 || b.cols[shifts].size == 0 {
		t.Fatalf("fixture missed mapped or gapped reads: %v", err)
	}
}

// Cached span reads must return exactly what a direct read returns,
// including near and past the end of the file, where the count and the
// readable prefix come back with the error.
func TestSpanCacheMatchesReadAt(t *testing.T) {
	rng := rand.New(rand.NewPCG(8, 8))
	data := make([]byte, 20000)
	for i := range data {
		data[i] = byte(rng.IntN(256))
	}
	f, err := os.Open(fasta(t, string(data)))
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	c := spanCache{file: f}
	for i := range 5000 {
		b := make([]byte, 1+rng.IntN(3000))
		off := int64(rng.IntN(len(data) + 100))
		if i%3 == 0 {
			off = int64(len(data) - rng.IntN(len(b)+50))
		}
		want := make([]byte, len(b))
		wantN, wantErr := f.ReadAt(want, off)
		n, err := c.ReadAt(b, off)
		if err != wantErr || n != wantN || !bytes.Equal(b[:n], want[:n]) {
			t.Fatalf("read %d at %d: %d %v, want %d %v", len(b), off, n, err, wantN, wantErr)
		}
	}
}

func TestPredict(t *testing.T) {
	seq := []byte("TAGGCGGGAACGGAGTAACCACGAACGCATTGCATTCCATCAGGTGGCTGTTAGCTTA")
	r := testRef(t, ">a\n"+string(seq), true)
	for _, rev := range []bool{false, true} {
		if rev {
			reverseComplement(seq)
		}
		dst := make([]byte, len(seq))
		p, err := r.predict(seq, dst)
		if err != nil || p != (prediction{position: 1, reverse: rev}) || !bytes.Equal(dst, seq) {
			t.Fatalf("prediction %+v: %v", p, err)
		}
	}
}

// scanOracle is the line parse of scan before the same-layout step, one
// bufio.Reader line at a time, hashing inline. It returns false where scan
// must fail.
func scanOracle(data []byte) (ends []int, runs []lineRun, id [32]byte, seqs [][]byte, ok bool) {
	in := bufio.NewReaderSize(bytes.NewReader(data), maxLine)
	identity := sha256.New()
	identity.Write([]byte("WGFQ2-FASTA\x01"))
	var name, seq []byte
	var offset int64
	total, start := 0, 0
	finish := func() bool {
		if total == start {
			return false
		}
		sum := sha256.Sum256(seq)
		identity.Write(binary.LittleEndian.AppendUint32(nil, uint32(len(name))))
		identity.Write(name)
		identity.Write(binary.LittleEndian.AppendUint32(nil, uint32(total-start)))
		identity.Write(sum[:])
		ends, seqs, start, seq = append(ends, total), append(seqs, seq), total, nil
		return true
	}
	for {
		raw, err := in.ReadSlice('\n')
		if err != nil && err != io.EOF {
			return
		}
		if len(raw) == 0 {
			break
		}
		line := bytes.TrimSuffix(bytes.TrimSuffix(raw, []byte("\n")), []byte("\r"))
		switch {
		case len(line) == 0:
			return
		case line[0] == '>':
			if offset != 0 && !finish() {
				return
			}
			name = line[1:]
			if j := bytes.IndexAny(name, " \t"); j >= 0 {
				name = name[:j]
			}
			if len(name) == 0 {
				return
			}
			name = bytes.Clone(name)
		default:
			if offset == 0 {
				return
			}
			if total == start || runs[len(runs)-1].width != len(line) || runs[len(runs)-1].stride != len(raw) {
				runs = append(runs, lineRun{total, len(line), len(raw), offset})
			}
			total += len(line)
			seq = append(seq, line...)
		}
		offset += int64(len(raw))
	}
	if !finish() {
		return
	}
	copy(id[:], identity.Sum(nil))
	return ends, runs, id, seqs, true
}

// randomFasta mixes long runs of one layout, which scan takes in
// same-layout steps, with every line shape that must end such a step.
func randomFasta(rng *rand.Rand) []byte {
	var b bytes.Buffer
	for c := range 1 + rng.IntN(4) {
		fmt.Fprintf(&b, ">c%d d\n", c)
		width := 1 + rng.IntN(80)
		lines := rng.IntN(40)
		if rng.IntN(6) == 0 {
			lines = 3000 + rng.IntN(30000) // past fastLayoutBytes and a 1 MiB seed batch
		}
		eol := "\n"
		if rng.IntN(3) == 0 {
			eol = "\r\n"
		}
		for range lines {
			line := make([]byte, width)
			for i := range line {
				line[i] = "ACGTNacgt"[rng.IntN(9)]
			}
			switch rng.IntN(400) {
			case 0:
				line[0] = '>'
			case 1:
				line[len(line)-1] = '\r'
			case 2:
				line[rng.IntN(len(line))] = '\n'
			case 3:
				line = line[:rng.IntN(len(line))]
			case 4:
				width = 1 + rng.IntN(80)
			case 5:
				eol = "\r\n"
			case 6:
				eol = "\n"
			}
			b.Write(line)
			b.WriteString(eol)
		}
	}
	if rng.IntN(4) == 0 {
		b.Truncate(b.Len() - 1 - rng.IntN(min(b.Len(), 3)))
	}
	return b.Bytes()
}

// The same-layout step must split, accept and reject exactly as the line
// parse it shortcuts, with and without the seed index.
func TestScanMatchesLineOracle(t *testing.T) {
	rng := rand.New(rand.NewPCG(32, 5))
	for trial := range 300 {
		data := randomFasta(rng)
		if trial%10 == 0 {
			// Over 1 MiB of bases in one contig, so the seed index takes
			// several batches within same-layout steps.
			data = append(data, ">big\n"...)
			for range 20000 {
				for range 61 {
					data = append(data, "ACGT"[rng.IntN(4)])
				}
				data = append(data, '\n')
			}
		}
		checkScanOracle(t, fmt.Sprint("trial ", trial), data, trial%2 == 0)
	}
}

// checkScanOracle opens data as a reference and compares acceptance, contig
// ends, layout runs, identity and, with the index, the seed table with the
// line parse of scanOracle. It returns whether the oracle accepts data.
func checkScanOracle(t *testing.T, label string, data []byte, index bool) bool {
	t.Helper()
	ends, runs, id, seqs, ok := scanOracle(data)
	r, err := openReference(fasta(t, string(data)), index)
	if (err == nil) != ok {
		t.Fatalf("%s: error %v, oracle accepts %v", label, err, ok)
	}
	if !ok {
		return false
	}
	r.file.Close()
	if r.id != id || !slices.Equal(r.ends, ends) || !slices.Equal(r.runs, runs) {
		t.Fatalf("%s: ends %v runs %d, want %v runs %d", label, r.ends, len(r.runs), ends, len(runs))
	}
	if index {
		want := reference{seeds: make([]uint64, len(r.seeds))}
		for i, seq := range seqs {
			want.addSeeds(seq, ends[i]-len(seq))
		}
		if !slices.Equal(r.seeds, want.seeds) {
			t.Fatalf("%s: seed table differs", label)
		}
	}
	return true
}

// Sequence shapes the random files rarely or never contain, each checked
// against the line parse with and without the index.
func TestScanShapesMatchLineOracle(t *testing.T) {
	rng := rand.New(rand.NewPCG(9, 21))
	bases := func(n int, alphabet string) string {
		b := make([]byte, n)
		for i := range b {
			b[i] = alphabet[rng.IntN(len(alphabet))]
		}
		return string(b)
	}
	lines := func(count, width int, alphabet, eol string) string {
		var b strings.Builder
		for range count {
			b.WriteString(bases(width, alphabet))
			b.WriteString(eol)
		}
		return b.String()
	}
	const acgt, iupac = "ACGT", "ACGTRYKMSWBDHVNacgtrykmswbdhvn"
	// Lines of 63 bases and an LF fill one same-layout step exactly.
	step := fastLayoutBytes / 64
	shapes := map[string]string{
		"lines over 64 KiB":           ">a\n" + lines(3, fastLayoutBytes+5000, acgt, "\n") + bases(70, acgt) + "\n>b\n" + lines(2, 3*fastLayoutBytes, acgt, "\n"),
		"CRLF lines over 64 KiB":      ">a\r\n" + lines(2, fastLayoutBytes+1, acgt, "\r\n") + lines(5, 61, acgt, "\r\n"),
		"long lines between short":    ">a\n" + lines(40, 60, acgt, "\n") + lines(2, 200000, acgt, "\n") + lines(40, 60, acgt, "\n"),
		"IUPAC":                       ">a\n" + lines(3000, 60, iupac, "\n") + bases(17, iupac) + "\n>b x\n" + lines(50, 70, iupac, "\n"),
		"IUPAC CRLF":                  ">a\r\n" + lines(3000, 60, iupac, "\r\n") + ">b\r\n" + lines(9, 60, iupac, "\r\n"),
		"embedded >":                  ">a\n" + lines(20, 60, acgt, "\n") + "ACGT>" + bases(55, acgt) + "\n" + bases(59, acgt) + ">\n" + lines(20, 60, acgt, "\n"),
		"header after one step":       ">a\n" + lines(step+1, 63, acgt, "\n") + ">b\n" + lines(step, 63, acgt, "\n") + ">c\n" + bases(5, acgt) + "\n",
		"header within a step":        ">a\n" + lines(100, 60, acgt, "\n") + ">b\n" + lines(100, 60, acgt, "\n"),
		"header of the line width":    ">a\n" + lines(100, 60, acgt, "\n") + ">" + bases(59, acgt) + "\n" + lines(100, 60, acgt, "\n"),
		"CRLF header of line width":   ">a\r\n" + lines(100, 60, acgt, "\r\n") + ">" + bases(59, acgt) + "\r\n" + lines(100, 60, acgt, "\r\n"),
		"CRLF header within a step":   ">a\r\n" + lines(100, 60, acgt, "\r\n") + ">b\r\n" + lines(100, 60, acgt, "\r\n"),
		"short final line, no LF":     ">a\n" + lines(500, 60, acgt, "\n") + bases(13, acgt),
		"full final line, no LF":      ">a\n" + lines(500, 60, acgt, "\n") + bases(60, acgt),
		"short final line, no CRLF":   ">a\r\n" + lines(500, 60, acgt, "\r\n") + bases(13, acgt),
		"final CR, no LF":             ">a\r\n" + lines(500, 60, acgt, "\r\n") + bases(60, acgt) + "\r",
		"long final line, no LF":      ">a\n" + lines(3, 60, acgt, "\n") + bases(fastLayoutBytes+9, acgt),
		"empty line in a contig":      ">a\n" + lines(100, 60, acgt, "\n") + "\n" + lines(100, 60, acgt, "\n"),
		"empty CRLF line in a contig": ">a\r\n" + lines(100, 60, acgt, "\r\n") + "\r\n" + lines(100, 60, acgt, "\r\n"),
		"empty line at the end":       ">a\n" + lines(100, 60, acgt, "\n") + "\n",
		"empty line before a header":  ">a\n" + lines(100, 60, acgt, "\n") + "\n>b\n" + lines(3, 60, acgt, "\n"),
		"past the line buffer":        ">a\n" + lines((maxLine+maxLine/8)/61, 60, acgt, "\n") + bases(7, acgt) + "\n",
		"CRLF past the line buffer":   ">a\r\n" + lines((maxLine+maxLine/8)/62, 60, acgt, "\r\n") + bases(7, acgt),
	}
	for name, data := range shapes {
		for _, index := range []bool{false, true} {
			label := fmt.Sprintf("%s, index %v", name, index)
			if ok := checkScanOracle(t, label, []byte(data), index); ok == strings.HasPrefix(name, "empty") {
				t.Fatalf("%s: oracle accepts %v", label, ok)
			}
		}
	}
}

// fastaLines must split lines and report oversized ones exactly as a
// bufio.Reader of the same size, through short reads and buffer refills.
func TestFastaLinesMatchesBufio(t *testing.T) {
	rng := rand.New(rand.NewPCG(6, 1))
	for trial := range 500 {
		data := randomFasta(rng)
		if len(data) > 200<<10 {
			data = data[:200<<10]
		}
		size := 16 + rng.IntN(200)
		want := bufio.NewReaderSize(iotest.HalfReader(bytes.NewReader(data)), size)
		got := fastaLines{file: iotest.OneByteReader(bytes.NewReader(data)), buf: make([]byte, size)}
		if trial%2 == 0 {
			got.file = bytes.NewReader(data)
		}
		var queue [][]byte
		for {
			if len(queue) == 0 {
				line, err := got.next()
				queue = append(queue, line)
				if err == nil && len(line) > 0 && line[len(line)-1] == '\n' {
					width := len(bytes.TrimSuffix(line[:len(line)-1], []byte("\r")))
					if width > 0 {
						limit := rng.IntN(1000)
						step := got.sameLayout(width, len(line), limit)
						if len(step) > limit*len(line) {
							t.Fatalf("trial %d: %d bytes past a limit of %d lines", trial, len(step), limit)
						}
						for k := 0; k < len(step); k += len(line) {
							queue = append(queue, step[k:k+len(line)])
						}
					}
				}
				if err != nil {
					wantLine, wantErr := want.ReadSlice('\n')
					if wantErr != err {
						t.Fatalf("trial %d: error %v, want %v after %q", trial, err, wantErr, wantLine)
					}
					break
				}
			}
			line := queue[0]
			queue = queue[1:]
			wantLine, wantErr := want.ReadSlice('\n')
			if wantErr != nil && wantErr != io.EOF {
				t.Fatalf("trial %d: line %q, want error %v", trial, line, wantErr)
			}
			if !bytes.Equal(line, wantLine) {
				t.Fatalf("trial %d: line %q, want %q", trial, line, wantLine)
			}
			if len(line) == 0 {
				break
			}
		}
	}
}
