package viewer

import (
	"bytes"
	"crypto/sha256"
	"fmt"
	"io"
	"net/http"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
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

func TestFileRevisionApprovedOnlineOnlyTransitions(t *testing.T) {
	for _, online := range []bool{false, true} {
		t.Run(fmt.Sprintf("online_after_grant=%v", online), func(t *testing.T) {
			// Model different revisions on opposite sides of a hydration/eviction
			// transition. A nil handle proves approved grants do not read a revision.
			granted := grantedFile{approvedOnlineOnly: true, revision: fileRevision{usn: 123, digest: sha256.Sum256([]byte("resident bytes"))}}
			vf := &verifiedFile{meta: confined.FileMeta{IsOnlineOnly: online}}
			if !granted.matchesRevision(vf) {
				t.Fatal("approved cloud transition rejected by revision")
			}
			if revision, err := readGrantedFileRevision(nil, confined.FileMeta{IsOnlineOnly: !online}, true); err != nil || revision != (fileRevision{}) {
				t.Fatalf("grant read a cloud revision: %+v %v", revision, err)
			}
		})
	}
}

func TestViewerRevisionIOErrorIsNotForbidden(t *testing.T) {
	if got := mapViewerRevisionError(io.ErrUnexpectedEOF, "track.bam"); got.Status != http.StatusInternalServerError {
		t.Fatalf("I/O error status=%d, want 500", got.Status)
	}
}

func TestViewerRevisionOnlineOnlyErrorKeepsFilename(t *testing.T) {
	got := mapViewerRevisionError(confined.ErrOnlineOnly, "track.bam")
	if got.Status != http.StatusConflict || got.Message != "Make track.bam available on this device first." {
		t.Fatalf("online-only error: %+v", got)
	}
}
