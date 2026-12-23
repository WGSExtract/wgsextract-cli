package library

import (
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestBrowseFingerprintReusableBufferPreservesSampleBytes(t *testing.T) {
	root := realTempDir(t)
	dir, err := confined.OpenDirNoFollow(root)
	if err != nil {
		t.Fatal(err)
	}
	defer dir.Close()
	buffer := make([]byte, browseSampleBytes)
	for _, size := range []int{0, 1, 4095, 4096, 12288, 12289, 100000, 1} {
		content := make([]byte, size)
		for i := range content {
			content[i] = byte((i/41 + i) % 251)
		}
		path := filepath.Join(root, "sample.bin")
		if err := os.WriteFile(path, content, 0600); err != nil {
			t.Fatal(err)
		}
		fingerprint, stamp, err := computeBrowseFingerprintWithBuffer(dir, "sample.bin", buffer)
		if err != nil {
			t.Fatal(err)
		}
		expected := sha256.New()
		fmt.Fprintf(expected, "%d:%d:", size, stamp.MtimeNs)
		if size <= 12288 {
			expected.Write(content)
		} else {
			for _, offset := range []int{0, (size - 4096) / 2, size - 4096} {
				expected.Write(content[offset : offset+4096])
			}
		}
		if want := fmt.Sprintf("%x", expected.Sum(nil)); fingerprint != want {
			t.Fatalf("size %d: fingerprint=%s want=%s", size, fingerprint, want)
		}
		standalone, standaloneStamp, err := ComputeBrowseFingerprint(dir, "sample.bin")
		if err != nil || standalone != fingerprint || standaloneStamp != stamp {
			t.Fatalf("standalone mismatch at size %d: %v", size, err)
		}
	}
}
