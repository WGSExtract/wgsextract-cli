package viewer

import (
	"crypto/sha256"
	"errors"
	"io"
	"net/http"
	"os"
	"runtime"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

type fileRevision struct {
	usn    uint64
	digest [sha256.Size]byte
}

// readFileRevision supplements metadata on filesystems with deferred or coarse
// change times. The fallback reads at most 128 KiB; it cannot detect an interior
// edit to a larger file when all metadata also collides. Never scan whole genomes.
func readFileRevision(f *os.File, meta confined.FileMeta) (fileRevision, error) {
	var revision fileRevision
	if usn, ok := fileUSN(f); ok {
		revision.usn = usn
	} else if !meta.IsOnlineOnly && (runtime.GOOS == "windows" || meta.CtimeNs%1e9 == 0) {
		err := dataless.WithoutMaterialization(func() error {
			current, err := confined.FileHandleMeta(f)
			if err != nil {
				return err
			}
			if current.IsOnlineOnly {
				return confined.ErrOnlineOnly
			}
			revision.digest, err = boundedFileDigest(f, meta.Size)
			return err
		})
		if err != nil {
			return fileRevision{}, err
		}
	}
	after, err := confined.FileHandleMeta(f)
	if err != nil {
		return fileRevision{}, err
	}
	if after.ObjectID() != meta.ObjectID() || after.Size != meta.Size || after.MtimeNs != meta.MtimeNs || after.CtimeNs != meta.CtimeNs || after.IsOnlineOnly != meta.IsOnlineOnly {
		return fileRevision{}, confined.ErrFileBusy
	}
	if revision.usn != 0 {
		if usn, ok := fileUSN(f); !ok || usn != revision.usn {
			return fileRevision{}, confined.ErrFileBusy
		}
	}
	return revision, nil
}

// Approved cloud reads may hydrate or evict without changing the granted
// content. Their original identity/size/time checks still apply at the caller.
func readGrantedFileRevision(f *os.File, meta confined.FileMeta, approvedOnlineOnly bool) (fileRevision, error) {
	if approvedOnlineOnly {
		return fileRevision{}, nil
	}
	return readFileRevision(f, meta)
}

func mapViewerRevisionError(err error, canonical string) *auth.HTTPError {
	if errors.Is(err, confined.ErrFileBusy) || errors.Is(err, confined.ErrOnlineOnly) {
		return toHTTPError(mapViewerOpenError(err, canonical))
	}
	return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not verify viewer file contents."}
}

func (f grantedFile) matchesRevision(vf *verifiedFile) bool {
	if f.approvedOnlineOnly {
		return true
	}
	revision, err := readFileRevision(vf.file, vf.meta)
	return err == nil && revision == f.revision
}

// boundedFileDigest reads all small files, otherwise only the first and last
// 64 KiB. Size is separately pinned in grantedFile.
func boundedFileDigest(f io.ReaderAt, size int64) ([sha256.Size]byte, error) {
	const edge = 64 << 10
	h := sha256.New()
	var err error
	if size <= 2*edge {
		_, err = io.Copy(h, io.NewSectionReader(f, 0, size))
	} else {
		_, err = io.Copy(h, io.NewSectionReader(f, 0, edge))
		if err == nil {
			_, err = io.Copy(h, io.NewSectionReader(f, size-edge, edge))
		}
	}
	var digest [sha256.Size]byte
	copy(digest[:], h.Sum(nil))
	return digest, err
}
