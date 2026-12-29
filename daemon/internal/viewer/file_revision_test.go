package viewer

import (
	"bytes"
	"crypto/sha256"
	"testing"
)

func TestBoundedFileDigest(t *testing.T) {
	for _, size := range []int{0, 8, 128 << 10, 1 << 20} {
		content := bytes.Repeat([]byte{'a'}, size)
		got, err := boundedFileDigest(bytes.NewReader(content), int64(size))
		if err != nil {
			t.Fatal(err)
		}
		sampled := content
		if size > 128<<10 {
			sampled = append(append([]byte{}, content[:64<<10]...), content[size-(64<<10):]...)
		}
		if got != sha256.Sum256(sampled) {
			t.Fatalf("size %d: incorrect sampled digest", size)
		}
		if size > 0 {
			content[size-1] = 'b'
			changed, err := boundedFileDigest(bytes.NewReader(content), int64(size))
			if err != nil || changed == got {
				t.Fatalf("size %d: tail edit missed: %v", size, err)
			}
		}
	}
}
