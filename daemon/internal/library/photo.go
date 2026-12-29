package library

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	// MaxPhotoBytes caps person photo uploads and reads at 20 MiB, matching person_photo.py.
	MaxPhotoBytes int64 = 20 << 20
	// PhotoSniffBytes is the leading byte budget used for raster magic-byte sniffing.
	PhotoSniffBytes = 512
	// PhotoUploadStem is the canonical filename stem written on upload.
	PhotoUploadStem = "person_photo"
)

var (
	photoNameSeparatorsRe = regexp.MustCompile(`[\s_-]+`)

	genericPhotoStems = []string{
		"avatar",
		"person",
		"photo",
		"profile",
		"picture",
	}

	allowedPhotoExtensions = map[string]string{
		".jpg":  "image/jpeg",
		".jpeg": "image/jpeg",
		".png":  "image/png",
		".webp": "image/webp",
		".gif":  "image/gif",
		".avif": "image/avif",
		".heic": "image/heic",
		".heif": "image/heif",
	}

	mediaTypeToPhotoExt = map[string]string{
		"image/jpeg": ".jpg",
		"image/png":  ".png",
		"image/webp": ".webp",
		"image/gif":  ".gif",
		"image/avif": ".avif",
		"image/heic": ".heic",
		"image/heif": ".heif",
	}

	avifBrands     = map[string]struct{}{"avif": {}, "avis": {}}
	heicBrands     = map[string]struct{}{"heic": {}, "heix": {}, "hevc": {}, "hevx": {}}
	heifContainers = map[string]struct{}{"mif1": {}, "msf1": {}}
	heifBrands     = map[string]struct{}{"mif1": {}, "msf1": {}, "heim": {}, "heis": {}, "hevm": {}, "hevs": {}}
)

// Clone returns a copy of a.
func (a *LibraryAvatar) Clone() *LibraryAvatar {
	if a == nil {
		return nil
	}
	cp := *a
	return &cp
}

// DetectedPhoto describes a verified local regular raster image inside a person's folder.
type DetectedPhoto struct {
	Folder      string
	RelPath     string
	MediaType   string
	SizeBytes   int64
	MtimeNs     int64
	MtimeMs     int64
	ETag        string
	Removable   bool
	id          confined.ObjectID
	CtimeNs     int64
	BirthTimeNs int64
}

// ToWire projects d onto the HTTP LibraryAvatar JSON object.
func (d DetectedPhoto) ToWire() LibraryAvatar {
	return LibraryAvatar{
		Path:      d.RelPath,
		Mtime:     d.MtimeMs,
		MediaType: d.MediaType,
		ETag:      d.ETag,
		Removable: d.Removable,
	}
}

// OpenedPersonPhoto holds an open, verified, confined file handle for serving a person photo.
type OpenedPersonPhoto struct {
	File     *os.File
	Detected DetectedPhoto
	Meta     confined.FileMeta
}

// Close releases the underlying file handle.
func (p *OpenedPersonPhoto) Close() error {
	if p == nil || p.File == nil {
		return nil
	}
	return p.File.Close()
}

// IsAllowedPhotoMediaType reports whether mt is an allow-listed raster avatar MIME type.
func IsAllowedPhotoMediaType(mt string) bool {
	_, ok := mediaTypeToPhotoExt[mt]
	return ok
}

// SniffImageType identifies a supported raster image format from its leading bytes,
// strictly rejecting non-images and active formats such as SVG regardless of filename.
func SniffImageType(head []byte) string {
	if len(head) < 3 {
		return ""
	}
	if head[0] == 0xff && head[1] == 0xd8 && head[2] == 0xff {
		return "image/jpeg"
	}
	if bytes.HasPrefix(head, []byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'}) {
		return "image/png"
	}
	if bytes.HasPrefix(head, []byte("GIF87a")) || bytes.HasPrefix(head, []byte("GIF89a")) {
		return "image/gif"
	}
	if len(head) >= 12 && bytes.Equal(head[0:4], []byte("RIFF")) && bytes.Equal(head[8:12], []byte("WEBP")) {
		return "image/webp"
	}
	if len(head) >= 16 && bytes.Equal(head[4:8], []byte("ftyp")) {
		boxSize := binary.BigEndian.Uint32(head[0:4])
		if boxSize != 0 && (boxSize < 16 || boxSize%4 != 0) {
			return ""
		}
		end := len(head)
		if boxSize != 0 && int(boxSize) < end {
			end = int(boxSize)
		}
		major := string(head[8:12])
		var compat []string
		for i := 16; i+4 <= end; i += 4 {
			compat = append(compat, string(head[i:i+4]))
		}
		if _, ok := avifBrands[major]; ok {
			return "image/avif"
		}
		if _, isContainer := heifContainers[major]; isContainer {
			for _, b := range compat {
				if _, ok := avifBrands[b]; ok {
					return "image/avif"
				}
			}
		}
		if _, ok := heicBrands[major]; ok {
			return "image/heic"
		}
		if _, isContainer := heifContainers[major]; isContainer {
			for _, b := range compat {
				if _, ok := heicBrands[b]; ok {
					return "image/heic"
				}
			}
		}
		if _, ok := heifBrands[major]; ok {
			return "image/heif"
		}
	}
	return ""
}

// PhotoETag computes the stable 32-hex content-version token matching photo_etag() in Python.
func PhotoETag(meta confined.FileMeta) string {
	if !meta.ObjectID().Valid() {
		return ""
	}
	identityNs := meta.BirthTimeNs
	if identityNs == 0 {
		identityNs = meta.CtimeNs
	}
	version := fmt.Sprintf("(%d, %s, %d, %d, %d)", meta.Dev, meta.FileIDText(), meta.Size, meta.MtimeNs, identityNs)
	sum := sha256.Sum256([]byte(version))
	return hex.EncodeToString(sum[:])[:32]
}

func photoNameKey(raw string) string {
	return strings.Trim(photoNameSeparatorsRe.ReplaceAllString(strings.ToLower(raw), "_"), "_")
}

func personPhotoNameKeys(folder, personName string) []string {
	var keys []string
	add := func(raw string) {
		if raw == "" {
			return
		}
		k := photoNameKey(raw)
		if k == "" {
			return
		}
		for _, existing := range keys {
			if existing == k {
				return
			}
		}
		keys = append(keys, k)
	}
	add(personName)
	add(filepath.Base(folder))
	return keys
}

func isAllowedPhotoFilename(name string) bool {
	if strings.HasPrefix(name, ".") {
		return false
	}
	_, ok := allowedPhotoExtensions[strings.ToLower(filepath.Ext(name))]
	return ok
}

func isUploadPhotoName(name string) bool {
	ext := strings.ToLower(filepath.Ext(name))
	if _, ok := allowedPhotoExtensions[ext]; !ok {
		return false
	}
	stem := strings.TrimSuffix(name, filepath.Ext(name))
	return strings.EqualFold(stem, PhotoUploadStem)
}

func eligiblePhotoRank(name string, personKeys []string) ([2]int, bool) {
	if strings.HasPrefix(name, ".") {
		return [2]int{}, false
	}
	rawExt := filepath.Ext(name)
	if _, ok := allowedPhotoExtensions[strings.ToLower(rawExt)]; !ok {
		return [2]int{}, false
	}
	stem := strings.TrimSuffix(name, rawExt)
	folded := strings.ToLower(stem)
	if folded == PhotoUploadStem {
		return [2]int{0, 0}, true
	}
	key := photoNameKey(stem)
	if key != "" {
		for i, pk := range personKeys {
			if pk == key {
				return [2]int{1, i}, true
			}
		}
	}
	for i, gs := range genericPhotoStems {
		if folded == gs {
			return [2]int{2, i}, true
		}
	}
	return [2]int{}, false
}

func readDirNamesBounded(ctx context.Context, dirFD *os.File, maxEntries int) ([]string, bool, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if maxEntries <= 0 {
		maxEntries = MaxEntries
	}
	readCap := maxEntries + 1
	var names []string
	for len(names) < readCap {
		if err := ctx.Err(); err != nil {
			return nil, false, err
		}
		batch := readCap - len(names)
		if batch > readDirBatchSize {
			batch = readDirBatchSize
		}
		chunk, rerr := dirFD.ReadDir(batch)
		for _, de := range chunk {
			names = append(names, de.Name())
		}
		if rerr != nil {
			if errors.Is(rerr, io.EOF) {
				break
			}
			return nil, false, rerr
		}
		if len(chunk) == 0 {
			break
		}
	}
	if len(names) > maxEntries {
		return nil, true, nil
	}
	return names, false, nil
}

// DetectPersonPhoto detects the highest-precedence valid raster image directly inside folder
// without following any symlinks or reparse points and without materializing online-only files,
// bounded by MaxEntries and failing closed on directory truncation.
func DetectPersonPhoto(
	ctx context.Context,
	folder string,
	personName string,
	isOnlineOnly func(context.Context, string) (bool, error),
) *DetectedPhoto {
	return DetectPersonPhotoWithLimit(ctx, folder, personName, MaxEntries, isOnlineOnly)
}

// DetectPersonPhotoWithLimit detects the highest-precedence valid raster image directly inside
// folder using at most maxEntries directory entries and failing closed if the directory exceeds
// that budget.
func DetectPersonPhotoWithLimit(
	ctx context.Context,
	folder string,
	personName string,
	maxEntries int,
	isOnlineOnly func(context.Context, string) (bool, error),
) *DetectedPhoto {
	photo, _ := detectPersonPhotoWithLimit(ctx, folder, personName, maxEntries, isOnlineOnly)
	return photo
}

func detectPersonPhotoWithLimit(
	ctx context.Context,
	folder string,
	personName string,
	maxEntries int,
	isOnlineOnly func(context.Context, string) (bool, error),
) (*DetectedPhoto, error) {
	if folder == "" {
		return nil, nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}

	cleaned := filepath.Clean(folder)
	dirFD, err := confined.OpenDirNoFollow(cleaned)
	if err != nil {
		return nil, nil
	}
	defer dirFD.Close()

	names, truncated, err := readDirNamesBounded(ctx, dirFD, maxEntries)
	if err != nil || truncated || len(names) == 0 {
		return nil, nil
	}
	return detectPersonPhotoInDirFD(ctx, dirFD, cleaned, personName, names, isOnlineOnly)
}

func detectPersonPhotoFromCandidates(
	ctx context.Context,
	folder string,
	personName string,
	names []string,
	isOnlineOnly func(context.Context, string) (bool, error),
) *DetectedPhoto {
	if folder == "" || len(names) == 0 {
		return nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}

	cleaned := filepath.Clean(folder)
	dirFD, err := confined.OpenDirNoFollow(cleaned)
	if err != nil {
		return nil
	}
	defer dirFD.Close()

	photo, _ := detectPersonPhotoInDirFD(ctx, dirFD, cleaned, personName, names, isOnlineOnly)
	return photo
}

func detectPersonPhotoInDirFD(
	ctx context.Context,
	dirFD *os.File,
	folder string,
	personName string,
	names []string,
	isOnlineOnly func(context.Context, string) (bool, error),
) (*DetectedPhoto, error) {
	personKeys := personPhotoNameKeys(folder, personName)
	type candidate struct {
		name     string
		rank     [2]int
		mtimeKey int64
		meta     confined.FileMeta
	}
	var cands []candidate
	for _, name := range names {
		if ctx.Err() != nil {
			return nil, nil
		}
		rank, ok := eligiblePhotoRank(name, personKeys)
		if !ok {
			continue
		}
		meta, err := confined.StatChildNoFollow(dirFD, name)
		if err != nil || meta.IsSymlink || !meta.IsRegular || meta.IsOnlineOnly || meta.Size <= 0 || meta.Size > MaxPhotoBytes {
			continue
		}
		var mtimeKey int64
		if rank[0] == 0 {
			mtimeKey = -meta.MtimeNs
		}
		cands = append(cands, candidate{name: name, rank: rank, mtimeKey: mtimeKey, meta: meta})
	}
	if len(cands) == 0 {
		return nil, nil
	}
	sort.Slice(cands, func(i, j int) bool {
		if cands[i].rank[0] != cands[j].rank[0] {
			return cands[i].rank[0] < cands[j].rank[0]
		}
		if cands[i].rank[1] != cands[j].rank[1] {
			return cands[i].rank[1] < cands[j].rank[1]
		}
		if cands[i].mtimeKey != cands[j].mtimeKey {
			return cands[i].mtimeKey < cands[j].mtimeKey
		}
		li, lj := strings.ToLower(cands[i].name), strings.ToLower(cands[j].name)
		if li != lj {
			return li < lj
		}
		return cands[i].name < cands[j].name
	})

	var identityErr error
	for _, cand := range cands {
		if ctx.Err() != nil {
			return nil, nil
		}
		meta := cand.meta
		fullPath := filepath.Join(folder, cand.name)
		if online, oerr := isOnlineOnly(ctx, fullPath); oerr != nil || online {
			continue
		}
		var (
			sniffed  string
			openMeta confined.FileMeta
		)
		readErr := dataless.WithoutMaterialization(func() error {
			f, oerr := confined.OpenChildFileNoFollow(dirFD, cand.name, false)
			if oerr != nil {
				return oerr
			}
			defer f.Close()
			om, merr := confined.FileHandleMeta(f)
			if merr != nil || !om.IsRegular || om.IsOnlineOnly || om.Size <= 0 || om.Size > MaxPhotoBytes {
				return confined.ErrNotRegular
			}
			if !om.ObjectID().Valid() || !meta.ObjectID().Valid() {
				return confined.ErrUnknownIdentity
			}
			if !om.SameObject(meta) || om.Size != meta.Size || om.MtimeNs != meta.MtimeNs {
				return confined.ErrNotRegular
			}
			buf := make([]byte, PhotoSniffBytes)
			n, rerr := io.ReadFull(f, buf)
			if rerr != nil && !errors.Is(rerr, io.EOF) && !errors.Is(rerr, io.ErrUnexpectedEOF) {
				return rerr
			}
			mt := SniffImageType(buf[:n])
			if mt == "" {
				return confined.ErrNotRegular
			}
			sniffed = mt
			openMeta = om
			return nil
		})
		if readErr != nil || sniffed == "" {
			if errors.Is(readErr, confined.ErrUnknownIdentity) {
				identityErr = readErr
			}
			continue
		}
		return &DetectedPhoto{
			Folder:      folder,
			RelPath:     cand.name,
			MediaType:   sniffed,
			SizeBytes:   openMeta.Size,
			MtimeNs:     openMeta.MtimeNs,
			MtimeMs:     openMeta.MtimeNs / 1_000_000,
			ETag:        PhotoETag(openMeta),
			Removable:   isUploadPhotoName(cand.name),
			id:          openMeta.ObjectID(),
			CtimeNs:     openMeta.CtimeNs,
			BirthTimeNs: openMeta.BirthTimeNs,
		}, nil
	}
	return nil, identityErr
}

// folderPhotoLocks serializes photo writes and removals per canonical folder path.
var (
	folderPhotoLocksMu sync.Mutex
	folderPhotoLocks   = make(map[string]*folderLockEntry)
)

type folderLockEntry struct {
	mu   sync.Mutex
	refs int
}

func lockPersonPhotoFolder(folder string) func() {
	key := PathKey(folder)
	folderPhotoLocksMu.Lock()
	entry, ok := folderPhotoLocks[key]
	if !ok {
		entry = &folderLockEntry{}
		folderPhotoLocks[key] = entry
	}
	entry.refs++
	folderPhotoLocksMu.Unlock()

	entry.mu.Lock()
	return func() {
		entry.mu.Unlock()
		folderPhotoLocksMu.Lock()
		entry.refs--
		if entry.refs <= 0 {
			delete(folderPhotoLocks, key)
		}
		folderPhotoLocksMu.Unlock()
	}
}

type personPhotoTarget struct {
	owner        string
	personName   string
	maxEntries   int
	isOnlineOnly func(context.Context, string) (bool, error)
}

func (s *Service) resolvePersonPhotoTarget(
	ctx context.Context,
	personID string,
	snapOpts SnapshotOptions,
	requireFolderConflict bool,
) (*personPhotoTarget, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}

	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	for {
		full, _, _, normRoots, opts, startGen, isOnlineOnly, err := s.loadFullSnapshotLocked(ctx, snapOpts, nil)
		if err != nil {
			return nil, err
		}
		if s.cache.currentGen() != startGen {
			continue
		}

		var found *LibraryPerson
		for i := range full.People {
			if full.People[i].ID == personID {
				found = &full.People[i]
				break
			}
		}
		if found == nil {
			return nil, &APIError{
				Status:  http.StatusNotFound,
				Code:    "not_found",
				Message: "This person is no longer available.",
			}
		}

		if snapOpts.RedactRemote {
			// Fail closed: withhold photos for people whose genome-config.toml is unreadable
			// or whose files are all withheld from remote view.
			if found.CatalogUnreadable {
				return nil, &APIError{
					Status:  http.StatusNotFound,
					Code:    "not_found",
					Message: "This person is no longer available.",
				}
			}
			if len(found.Files) > 0 {
				anyVisible := false
				for _, f := range found.Files {
					if !f.withholdRemote {
						anyVisible = true
						break
					}
				}
				if !anyVisible {
					return nil, &APIError{
						Status:  http.StatusNotFound,
						Code:    "not_found",
						Message: "This person is no longer available.",
					}
				}
			}
		}

		// Preserve exact POSIX folder spellings (e.g. "Alice " vs "Alice") without trimming.
		owner := found.Location
		if owner == "" {
			if requireFolderConflict {
				return nil, &APIError{
					Status:  http.StatusConflict,
					Code:    "no_person_folder",
					Message: "This person does not have a folder for a photo.",
				}
			}
			return nil, &APIError{
				Status:  http.StatusNotFound,
				Code:    "not_found",
				Message: "No photo found for this person.",
			}
		}

		normMG := normalizeConfiguredPath(opts.MyGenomesRoot)
		allowed := effectiveScanRoots(normRoots, normMG)
		inAllowed := false
		for _, root := range allowed {
			if isPathWithinRoot(owner, root) {
				inAllowed = true
				break
			}
		}
		if !inAllowed {
			return nil, &APIError{
				Status:  http.StatusForbidden,
				Code:    "path_not_allowed",
				Message: "Person folder is outside allowed roots.",
			}
		}

		return &personPhotoTarget{
			owner:        filepath.Clean(owner),
			personName:   found.Name,
			maxEntries:   opts.MaxEntries,
			isOnlineOnly: isOnlineOnly,
		}, nil
	}
}

// OpenPersonPhoto enforces library visibility (failing closed for remote sessions when
// RedactRemote is true), detects the person's highest-precedence avatar photo, and opens
// it safely without following symlinks/reparse points or materializing online-only files.
func (s *Service) OpenPersonPhoto(ctx context.Context, personID string, snapOpts SnapshotOptions) (*OpenedPersonPhoto, error) {
	target, err := s.resolvePersonPhotoTarget(ctx, personID, snapOpts, false)
	if err != nil {
		return nil, err
	}
	detected, detectErr := detectPersonPhotoWithLimit(ctx, target.owner, target.personName, target.maxEntries, target.isOnlineOnly)
	if detectErr != nil {
		return nil, mapPhotoOpenError(detectErr)
	}
	if detected == nil {
		return nil, &APIError{
			Status:  http.StatusNotFound,
			Code:    "not_found",
			Message: "No photo found for this person.",
		}
	}

	dirFD, derr := confined.OpenDirNoFollow(target.owner)
	if derr != nil {
		return nil, mapPhotoOpenError(derr)
	}
	defer dirFD.Close()

	var (
		opened   *os.File
		openMeta confined.FileMeta
	)
	err = dataless.WithoutMaterialization(func() error {
		pre, serr := confined.StatChildNoFollow(dirFD, detected.RelPath)
		if serr != nil {
			return serr
		}
		if pre.IsSymlink {
			return confined.ErrSymlink
		}
		if !pre.IsRegular {
			return confined.ErrNotRegular
		}
		if pre.IsOnlineOnly {
			return confined.ErrOnlineOnly
		}
		if online, oerr := target.isOnlineOnly(ctx, filepath.Join(target.owner, detected.RelPath)); oerr != nil || online {
			return confined.ErrOnlineOnly
		}

		f, oerr := confined.OpenChildFileNoFollow(dirFD, detected.RelPath, false)
		if oerr != nil {
			return oerr
		}
		meta, merr := confined.FileHandleMeta(f)
		if merr != nil {
			_ = f.Close()
			return merr
		}
		if !meta.IsRegular || meta.IsOnlineOnly || meta.Size <= 0 || meta.Size > MaxPhotoBytes {
			_ = f.Close()
			return confined.ErrNotRegular
		}
		id, ok := meta.CompleteID()
		if !ok {
			_ = f.Close()
			return confined.ErrUnknownIdentity
		}
		if id != detected.id || meta.Size != detected.SizeBytes ||
			meta.MtimeNs != detected.MtimeNs || PhotoETag(meta) != detected.ETag {
			_ = f.Close()
			return errPhotoChanged
		}
		head := make([]byte, PhotoSniffBytes)
		n, rerr := io.ReadFull(f, head)
		if rerr != nil && !errors.Is(rerr, io.EOF) && !errors.Is(rerr, io.ErrUnexpectedEOF) {
			_ = f.Close()
			return rerr
		}
		if SniffImageType(head[:n]) != detected.MediaType {
			_ = f.Close()
			return errPhotoChanged
		}
		if _, serr := f.Seek(0, io.SeekStart); serr != nil {
			_ = f.Close()
			return serr
		}
		afterMeta, aerr := confined.FileHandleMeta(f)
		if aerr == nil && !afterMeta.ObjectID().Valid() {
			_ = f.Close()
			return confined.ErrUnknownIdentity
		}
		if aerr != nil || !afterMeta.SameObject(meta) ||
			afterMeta.Size != meta.Size || afterMeta.MtimeNs != meta.MtimeNs || afterMeta.CtimeNs != meta.CtimeNs {
			_ = f.Close()
			return errPhotoChanged
		}
		opened = f
		openMeta = afterMeta
		return nil
	})
	if err != nil {
		return nil, mapPhotoOpenError(err)
	}
	return &OpenedPersonPhoto{
		File:     opened,
		Detected: *detected,
		Meta:     openMeta,
	}, nil
}

// UploadPersonPhoto validates image bytes, atomically writes person_photo.<ext> into the
// person's folder without following any symlinks or reparse points, removes superseded
// person_photo.* files, invalidates the library cache, and returns the saved avatar metadata.
func (s *Service) UploadPersonPhoto(ctx context.Context, personID string, data []byte) (*LibraryAvatar, error) {
	return s.uploadPersonPhoto(ctx, personID, data, confined.StatChildNoFollow)
}

// The saved-file stat is injected to exercise unavailable identities on any filesystem.
func (s *Service) uploadPersonPhoto(ctx context.Context, personID string, data []byte,
	statSaved func(*os.File, string) (confined.FileMeta, error)) (*LibraryAvatar, error) {
	if len(data) == 0 {
		return nil, &APIError{Status: http.StatusBadRequest, Code: "usage", Message: "Photo upload cannot be empty."}
	}
	if int64(len(data)) > MaxPhotoBytes {
		return nil, &APIError{Status: http.StatusRequestEntityTooLarge, Code: "too_large", Message: "Photo exceeds the 20 MiB size limit."}
	}
	sniffLen := len(data)
	if sniffLen > PhotoSniffBytes {
		sniffLen = PhotoSniffBytes
	}
	mediaType := SniffImageType(data[:sniffLen])
	if mediaType == "" {
		return nil, &APIError{
			Status:  http.StatusUnsupportedMediaType,
			Code:    "unsupported_media_type",
			Message: "Unsupported image format. Choose a JPEG, PNG, WebP, GIF, AVIF, or HEIC image.",
		}
	}
	targetName := PhotoUploadStem + mediaTypeToPhotoExt[mediaType]

	s.policyMu.RLock()
	defer s.policyMu.RUnlock()

	if s.StateDirInAllowedRoots() {
		return nil, errLibraryReadOnly("Photo edits need state outside the genome folders.")
	}

	target, err := s.resolvePersonPhotoTarget(ctx, personID, SnapshotOptions{IncludeUnlisted: true}, true)
	if err != nil {
		return nil, err
	}

	unlockFolder := lockPersonPhotoFolder(target.owner)
	defer unlockFolder()

	dirFD, derr := confined.OpenDirNoFollow(target.owner)
	if derr != nil {
		return nil, mapPhotoWriteError(derr, "Could not save person photo.")
	}
	defer dirFD.Close()

	if err := preparePhotoFileEdit(dirFD, targetName); err != nil {
		return nil, mapPhotoWriteError(err, "Could not save person photo.")
	}
	if werr := confined.WriteFileAtomicInDirPreserveMode(dirFD, targetName, data); werr != nil {
		return nil, mapPhotoWriteError(werr, "Could not save person photo.")
	}
	savedMeta, serr := statSaved(dirFD, targetName)
	savedID, hasSavedID := savedMeta.CompleteID()
	if serr != nil || savedMeta.IsSymlink || !savedMeta.IsRegular {
		return nil, &APIError{Status: http.StatusInternalServerError, Code: "io_error", Message: "Could not verify saved person photo."}
	}
	if !hasSavedID {
		// The write succeeded even though its identity cannot be verified.
		if ierr := s.invalidateCacheDurable(); ierr != nil {
			return nil, ierr
		}
		if regPath := strings.TrimSpace(s.RegistryPath()); regPath != "" {
			InvalidatePersonPhotoThumbnails(filepath.Dir(regPath), personID)
		}
		return nil, &APIError{Status: http.StatusConflict, Code: "photo_saved_not_selected", Message: "The uploaded photo was saved, but could not be selected. The drive did not provide a file ID to verify it."}
	}

	savedDetected := DetectedPhoto{
		Folder:      target.owner,
		RelPath:     targetName,
		MediaType:   mediaType,
		SizeBytes:   savedMeta.Size,
		MtimeNs:     savedMeta.MtimeNs,
		MtimeMs:     savedMeta.MtimeNs / 1_000_000,
		ETag:        PhotoETag(savedMeta),
		Removable:   true,
		id:          savedID,
		CtimeNs:     savedMeta.CtimeNs,
		BirthTimeNs: savedMeta.BirthTimeNs,
	}

	// Remove older superseded person_photo.* regular files while leaving all other files intact.
	// Skip the exact saved filename or entries with the same complete file identity so
	// case variants like PERSON_PHOTO.JPG on case-sensitive filesystems are properly removed.
	var cleanupErr error
	names, truncated, rerr := readDirNamesBounded(ctx, dirFD, target.maxEntries)
	if rerr != nil {
		cleanupErr = rerr
	} else if truncated {
		cleanupErr = errPhotoDirTruncated
	} else {
		cleanupErr = cleanupSupersededPhotos(names, targetName, savedMeta,
			func(name string) (confined.FileMeta, error) { return confined.StatChildNoFollow(dirFD, name) },
			func(name string) error {
				if err := preparePhotoFileEdit(dirFD, name); err != nil {
					return err
				}
				return confined.UnlinkChildNoFollow(dirFD, name)
			})
	}

	if ierr := s.invalidateCacheDurable(); ierr != nil {
		return nil, ierr
	}
	if regPath := strings.TrimSpace(s.RegistryPath()); regPath != "" {
		InvalidatePersonPhotoThumbnails(filepath.Dir(regPath), personID)
	}

	if cleanupErr != nil {
		active := DetectPersonPhotoWithLimit(ctx, target.owner, "", target.maxEntries, target.isOnlineOnly)
		if !isSameDetectedPhoto(active, savedDetected) {
			return nil, mapPhotoCleanupError(cleanupErr)
		}
	}

	avatar := savedDetected.ToWire()
	return &avatar, nil
}

// DeletePersonPhoto removes only uploaded person_photo.* regular files from the person's
// folder without following symlinks or reparse points, invalidates the cache, and returns
// whether any file was removed along with any remaining fallback detected avatar.
func (s *Service) DeletePersonPhoto(ctx context.Context, personID string) (bool, *LibraryAvatar, error) {
	s.policyMu.RLock()
	defer s.policyMu.RUnlock()

	if s.StateDirInAllowedRoots() {
		return false, nil, errLibraryReadOnly("Photo edits need state outside the genome folders.")
	}

	target, err := s.resolvePersonPhotoTarget(ctx, personID, SnapshotOptions{IncludeUnlisted: true}, true)
	if err != nil {
		return false, nil, err
	}

	unlockFolder := lockPersonPhotoFolder(target.owner)
	defer unlockFolder()

	dirFD, derr := confined.OpenDirNoFollow(target.owner)
	if derr != nil {
		return false, nil, mapPhotoWriteError(derr, "Could not remove person photo.")
	}
	defer dirFD.Close()

	names, truncated, rerr := readDirNamesBounded(ctx, dirFD, target.maxEntries)
	if rerr != nil {
		return false, nil, mapPhotoWriteError(rerr, "Could not remove person photo.")
	}
	if truncated {
		return false, nil, mapPhotoWriteError(errPhotoDirTruncated, "Could not remove person photo.")
	}
	removed := false
	var deleteErr error
	for _, name := range names {
		if !isUploadPhotoName(name) {
			continue
		}
		em, merr := confined.StatChildNoFollow(dirFD, name)
		if merr != nil {
			if errors.Is(merr, os.ErrNotExist) {
				continue
			}
			deleteErr = mapPhotoWriteError(merr, "Could not remove person photo.")
			break
		}
		if em.IsSymlink || !em.IsRegular {
			continue
		}
		if err := preparePhotoFileEdit(dirFD, name); err != nil {
			deleteErr = mapPhotoWriteError(err, "Could not remove person photo.")
			break
		}
		if uerr := s.unlinkPhoto(dirFD, name); uerr != nil {
			if errors.Is(uerr, os.ErrNotExist) {
				continue
			}
			deleteErr = mapPhotoWriteError(uerr, "Could not remove person photo.")
			break
		}
		removed = true
	}

	if deleteErr != nil && !removed {
		return false, nil, deleteErr
	}
	invalidateErr := s.invalidateCacheDurable()
	if regPath := strings.TrimSpace(s.RegistryPath()); regPath != "" {
		InvalidatePersonPhotoThumbnails(filepath.Dir(regPath), personID)
	}
	if err := errors.Join(deleteErr, invalidateErr); err != nil {
		return removed, nil, err
	}

	var nextAvatar *LibraryAvatar
	if detected := DetectPersonPhotoWithLimit(ctx, target.owner, target.personName, target.maxEntries, target.isOnlineOnly); detected != nil {
		w := detected.ToWire()
		nextAvatar = &w
	}
	return removed, nextAvatar, nil
}

var (
	errPhotoChanged      = errors.New("person photo changed")
	errPhotoDirTruncated = errors.New("person photo directory exceeded entry budget")
)

func isSameDetectedPhoto(detected *DetectedPhoto, saved DetectedPhoto) bool {
	return detected != nil &&
		strings.EqualFold(detected.RelPath, saved.RelPath) &&
		detected.MediaType == saved.MediaType &&
		saved.id.Valid() &&
		detected.id == saved.id &&
		detected.SizeBytes == saved.SizeBytes &&
		detected.MtimeNs == saved.MtimeNs &&
		detected.ETag == saved.ETag
}

// cleanupSupersededPhotos is the upload cleanup loop; injected operations keep
// complete-ID collisions and unavailable identities testable on every filesystem.
func cleanupSupersededPhotos(names []string, targetName string, savedMeta confined.FileMeta,
	stat func(string) (confined.FileMeta, error), unlink func(string) error) error {
	var cleanupErr error
	for _, name := range names {
		if name == targetName || !isUploadPhotoName(name) {
			continue
		}
		em, merr := stat(name)
		if merr != nil {
			if errors.Is(merr, os.ErrNotExist) {
				continue
			}
			if cleanupErr == nil || errors.Is(cleanupErr, confined.ErrUnknownIdentity) {
				cleanupErr = merr
			}
			continue
		}
		if em.IsSymlink || !em.IsRegular {
			continue
		}
		remove, identityErr := shouldRemoveSupersededPhoto(em, savedMeta)
		if identityErr != nil {
			log.Printf("wgsextractd: uploaded person photo saved; older photo %q left in place: %v", name, identityErr)
			if cleanupErr == nil {
				cleanupErr = identityErr
			}
		}
		if !remove {
			continue
		}
		if uerr := unlink(name); uerr != nil && !errors.Is(uerr, os.ErrNotExist) {
			if cleanupErr == nil || errors.Is(cleanupErr, confined.ErrUnknownIdentity) {
				cleanupErr = uerr
			}
		}
	}
	return cleanupErr
}

// An unknown ID cannot prove that an entry is distinct from the saved photo.
func shouldRemoveSupersededPhoto(entry, saved confined.FileMeta) (bool, error) {
	if !entry.ObjectID().Valid() || !saved.ObjectID().Valid() {
		return false, confined.ErrUnknownIdentity
	}
	return !entry.SameObject(saved), nil
}

func mapPhotoCleanupError(err error) error {
	log.Printf("wgsextractd: uploaded person photo saved but not selected; cleanup failed: %v", err)
	// Cleanup errors can contain absolute paths; keep their details in the daemon log.
	var cause string
	switch {
	case errors.Is(err, confined.ErrUnknownIdentity):
		cause = "The drive did not provide a file ID to verify an older photo; remove the older person_photo file and try again."
	case errors.Is(err, os.ErrPermission):
		cause = "Permission was denied while cleaning up older photos."
	case errors.Is(err, errPhotoDirTruncated):
		cause = "The person's folder has too many entries to confirm the selected photo."
	case errors.Is(err, confined.ErrSymlink):
		cause = "A symbolic link or reparse point prevented photo cleanup."
	case errors.Is(err, confined.ErrOutsideRoot):
		cause = "Photo cleanup was refused outside the allowed folder."
	default:
		cause = "An I/O error prevented photo cleanup."
	}
	return &APIError{
		Status:  http.StatusConflict,
		Code:    "photo_saved_not_selected",
		Message: "The uploaded photo was saved, but could not be selected. " + cause,
	}
}

func mapPhotoOpenError(err error) error {
	switch {
	case errors.Is(err, confined.ErrUnknownIdentity):
		return &APIError{Status: http.StatusConflict, Code: "file_identity_unavailable", Message: "The drive did not provide a file ID to verify the person photo."}
	case errors.Is(err, os.ErrNotExist):
		return &APIError{Status: http.StatusNotFound, Code: "not_found", Message: "No photo found for this person."}
	case errors.Is(err, errPhotoChanged), errors.Is(err, confined.ErrFileBusy):
		return &APIError{Status: http.StatusConflict, Code: "file_changed", Message: "Person photo changed while reading; try again."}
	case errors.Is(err, confined.ErrSymlink), errors.Is(err, confined.ErrOutsideRoot), errors.Is(err, os.ErrPermission):
		return &APIError{Status: http.StatusForbidden, Code: "path_not_allowed", Message: "Person photo is not accessible."}
	case errors.Is(err, confined.ErrOnlineOnly):
		return &APIError{Status: http.StatusNotFound, Code: "not_found", Message: "No photo found for this person."}
	default:
		return &APIError{Status: http.StatusConflict, Code: "file_changed", Message: "Person photo changed while reading; try again."}
	}
}

func mapPhotoWriteError(err error, fallbackMsg string) error {
	switch {
	case errors.Is(err, confined.ErrUnknownIdentity):
		return &APIError{Status: http.StatusConflict, Code: "file_identity_unavailable", Message: "The drive did not provide a file ID to verify the person photo or its folder."}
	case errors.Is(err, confined.ErrSymlink), errors.Is(err, confined.ErrOutsideRoot), errors.Is(err, os.ErrPermission):
		return &APIError{Status: http.StatusForbidden, Code: "path_not_allowed", Message: "Person folder is not accessible for photo edits."}
	case errors.Is(err, confined.ErrOnlineOnly):
		return &APIError{Status: http.StatusConflict, Code: "file_online_only", Message: "Person photo is online-only; make it available offline before editing."}
	default:
		return &APIError{Status: http.StatusInternalServerError, Code: "io_error", Message: fallbackMsg}
	}
}
