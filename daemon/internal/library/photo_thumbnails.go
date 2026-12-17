package library

import (
	"bytes"
	"container/list"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"image"
	"image/gif"
	"image/jpeg"
	"image/png"
	"io"
	"math"
	"os"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const (
	// MaxThumbnailBytes caps generated and cached person photo thumbnails at 1 MiB.
	MaxThumbnailBytes = 1 << 20
	// MaxThumbnailDecodePixels caps source bitmap area at 40 MP before full decode.
	MaxThumbnailDecodePixels int64 = 40_000_000

	thumbnailCacheDirName      = "photo_thumbs"
	maxThumbnailDecodeFailures = 256
	staleThumbnailTmpAge       = 300 * time.Second
)

var (
	thumbETagRe      = regexp.MustCompile(`^[a-f0-9]{32}$`)
	thumbCacheNameRe = regexp.MustCompile(`^[a-f0-9]{32}-(?:64|256)\.(?:jpg|png)$`)
	thumbTmpNameRe   = regexp.MustCompile(`^(?:\.thumb\.[a-f0-9]{16}\.tmp|\.wgse-tmp-[a-f0-9]{16})$`)

	// thumbnailDecodeSlots bounds peak decode memory (matching _DECODE_SLOTS in Python).
	thumbnailDecodeSlots = make(chan struct{}, 2)

	thumbDecodeFailMu   sync.Mutex
	thumbDecodeFailList = list.New()
	thumbDecodeFailMap  = make(map[string]*list.Element)
)

// PhotoThumbnailResult holds an encoded person photo thumbnail and its MIME type.
type PhotoThumbnailResult struct {
	Data      []byte
	MediaType string
}

// IsValidThumbnailSize reports whether size is an allow-listed avatar thumbnail dimension.
func IsValidThumbnailSize(size int) bool {
	return size == 64 || size == 256
}

// ThumbnailDecodeFailed reports whether thumbnail decoding for rawETag previously failed.
func ThumbnailDecodeFailed(rawETag string) bool {
	thumbDecodeFailMu.Lock()
	defer thumbDecodeFailMu.Unlock()
	_, ok := thumbDecodeFailMap[rawETag]
	return ok
}

// RememberThumbnailDecodeFailure records that rawETag could not be decoded for thumbnailing.
func RememberThumbnailDecodeFailure(rawETag string) {
	if rawETag == "" {
		return
	}
	thumbDecodeFailMu.Lock()
	defer thumbDecodeFailMu.Unlock()
	if elem, ok := thumbDecodeFailMap[rawETag]; ok {
		thumbDecodeFailList.MoveToBack(elem)
		return
	}
	elem := thumbDecodeFailList.PushBack(rawETag)
	thumbDecodeFailMap[rawETag] = elem
	for thumbDecodeFailList.Len() > maxThumbnailDecodeFailures {
		front := thumbDecodeFailList.Front()
		if front == nil {
			break
		}
		thumbDecodeFailList.Remove(front)
		if key, ok := front.Value.(string); ok {
			delete(thumbDecodeFailMap, key)
		}
	}
}

// GeneratePhotoThumbnail downscales raw to fit within size x size pixels using only the
// decoder matching the sniffed MIME type, honoring JPEG EXIF orientation and preserving
// alpha as PNG (or encoding opaque thumbnails as JPEG quality 82). Returns nil if the
// format is unsupported, exceeds MaxThumbnailDecodePixels, or fails to decode cleanly.
func GeneratePhotoThumbnail(raw []byte, size int) *PhotoThumbnailResult {
	if !IsValidThumbnailSize(size) || len(raw) == 0 || int64(len(raw)) > MaxPhotoBytes {
		return nil
	}
	sniffLen := len(raw)
	if sniffLen > PhotoSniffBytes {
		sniffLen = PhotoSniffBytes
	}
	sourceType := SniffImageType(raw[:sniffLen])
	if sourceType != "image/jpeg" && sourceType != "image/png" && sourceType != "image/gif" {
		return nil
	}

	thumbnailDecodeSlots <- struct{}{}
	defer func() { <-thumbnailDecodeSlots }()

	var (
		cfg image.Config
		err error
	)
	switch sourceType {
	case "image/jpeg":
		cfg, err = jpeg.DecodeConfig(bytes.NewReader(raw))
	case "image/png":
		cfg, err = png.DecodeConfig(bytes.NewReader(raw))
	case "image/gif":
		cfg, err = gif.DecodeConfig(bytes.NewReader(raw))
	}
	if err != nil || cfg.Width <= 0 || cfg.Height <= 0 || int64(cfg.Width)*int64(cfg.Height) > MaxThumbnailDecodePixels {
		return nil
	}

	var decoded image.Image
	switch sourceType {
	case "image/jpeg":
		decoded, err = jpeg.Decode(bytes.NewReader(raw))
	case "image/png":
		decoded, err = png.Decode(bytes.NewReader(raw))
	case "image/gif":
		decoded, err = gif.Decode(bytes.NewReader(raw))
	}
	if err != nil || decoded == nil {
		return nil
	}
	b := decoded.Bounds()
	srcW, srcH := b.Dx(), b.Dy()
	if srcW <= 0 || srcH <= 0 || int64(srcW)*int64(srcH) > MaxThumbnailDecodePixels {
		return nil
	}

	dstW, dstH := fitThumbnailDimensions(srcW, srcH, size)
	small := resampleAreaNRGBA(decoded, dstW, dstH)

	if sourceType == "image/jpeg" {
		if orient := parseJPEGExifOrientation(raw); orient >= 2 && orient <= 8 {
			small = applyExifOrientation(small, orient)
		}
	}

	var buf bytes.Buffer
	var mediaType string
	if nrgbaHasAlpha(small) {
		enc := png.Encoder{CompressionLevel: png.BestCompression}
		if err := enc.Encode(&buf, small); err != nil {
			return nil
		}
		mediaType = "image/png"
	} else {
		if err := jpeg.Encode(&buf, small, &jpeg.Options{Quality: 82}); err != nil {
			return nil
		}
		mediaType = "image/jpeg"
	}

	out := buf.Bytes()
	if len(out) == 0 || len(out) > MaxThumbnailBytes {
		return nil
	}
	outSniff := len(out)
	if outSniff > PhotoSniffBytes {
		outSniff = PhotoSniffBytes
	}
	if SniffImageType(out[:outSniff]) != mediaType {
		return nil
	}
	return &PhotoThumbnailResult{
		Data:      out,
		MediaType: mediaType,
	}
}

func fitThumbnailDimensions(srcW, srcH, maxSide int) (int, int) {
	if srcW <= maxSide && srcH <= maxSide {
		return srcW, srcH
	}
	if srcW >= srcH {
		dstW := maxSide
		dstH := int(math.Round(float64(srcH) * float64(maxSide) / float64(srcW)))
		if dstH < 1 {
			dstH = 1
		}
		return dstW, dstH
	}
	dstH := maxSide
	dstW := int(math.Round(float64(srcW) * float64(maxSide) / float64(srcH)))
	if dstW < 1 {
		dstW = 1
	}
	return dstW, dstH
}

// resampleAreaNRGBA converts src into a dstW x dstH NRGBA image using continuous
// box-area averaging in premultiplied space so high-ratio downscales stay crisp.
func resampleAreaNRGBA(src image.Image, dstW, dstH int) *image.NRGBA {
	b := src.Bounds()
	srcW, srcH := b.Dx(), b.Dy()
	dst := image.NewNRGBA(image.Rect(0, 0, dstW, dstH))

	if srcW == dstW && srcH == dstH {
		for y := 0; y < dstH; y++ {
			off := y * dst.Stride
			for x := 0; x < dstW; x++ {
				r, g, bl, a := src.At(b.Min.X+x, b.Min.Y+y).RGBA()
				if a == 0 {
					dst.Pix[off] = 0
					dst.Pix[off+1] = 0
					dst.Pix[off+2] = 0
					dst.Pix[off+3] = 0
				} else if a == 0xffff {
					dst.Pix[off] = uint8(r >> 8)
					dst.Pix[off+1] = uint8(g >> 8)
					dst.Pix[off+2] = uint8(bl >> 8)
					dst.Pix[off+3] = 255
				} else {
					dst.Pix[off] = uint8((r * 0xffff / a) >> 8)
					dst.Pix[off+1] = uint8((g * 0xffff / a) >> 8)
					dst.Pix[off+2] = uint8((bl * 0xffff / a) >> 8)
					dst.Pix[off+3] = uint8(a >> 8)
				}
				off += 4
			}
		}
		return dst
	}

	scaleX := float64(srcW) / float64(dstW)
	scaleY := float64(srcH) / float64(dstH)

	for dy := 0; dy < dstH; dy++ {
		sy0 := float64(dy) * scaleY
		sy1 := float64(dy+1) * scaleY
		iy0 := int(math.Floor(sy0))
		iy1 := int(math.Ceil(sy1))
		if iy0 < 0 {
			iy0 = 0
		}
		if iy1 > srcH {
			iy1 = srcH
		}

		dstOff := dy * dst.Stride
		for dx := 0; dx < dstW; dx++ {
			sx0 := float64(dx) * scaleX
			sx1 := float64(dx+1) * scaleX
			ix0 := int(math.Floor(sx0))
			ix1 := int(math.Ceil(sx1))
			if ix0 < 0 {
				ix0 = 0
			}
			if ix1 > srcW {
				ix1 = srcW
			}

			var sumR, sumG, sumB, sumA, sumW float64
			for sy := iy0; sy < iy1; sy++ {
				wy := math.Min(sy1, float64(sy+1)) - math.Max(sy0, float64(sy))
				if wy <= 0 {
					continue
				}
				for sx := ix0; sx < ix1; sx++ {
					wx := math.Min(sx1, float64(sx+1)) - math.Max(sx0, float64(sx))
					if wx <= 0 {
						continue
					}
					w := wx * wy
					r, g, bl, a := src.At(b.Min.X+sx, b.Min.Y+sy).RGBA()
					sumR += float64(r) * w
					sumG += float64(g) * w
					sumB += float64(bl) * w
					sumA += float64(a) * w
					sumW += w
				}
			}

			if sumW <= 0 || sumA <= 0 {
				dst.Pix[dstOff] = 0
				dst.Pix[dstOff+1] = 0
				dst.Pix[dstOff+2] = 0
				dst.Pix[dstOff+3] = 0
			} else {
				avgA := sumA / sumW
				// Unpremultiply RGB using accumulated premultiplied alpha.
				r8 := clampUint8(math.Round((sumR / sumA) * 255.0))
				g8 := clampUint8(math.Round((sumG / sumA) * 255.0))
				b8 := clampUint8(math.Round((sumB / sumA) * 255.0))
				a8 := clampUint8(math.Round((avgA / 65535.0) * 255.0))
				dst.Pix[dstOff] = r8
				dst.Pix[dstOff+1] = g8
				dst.Pix[dstOff+2] = b8
				dst.Pix[dstOff+3] = a8
			}
			dstOff += 4
		}
	}
	return dst
}

func clampUint8(v float64) uint8 {
	if v <= 0 {
		return 0
	}
	if v >= 255 {
		return 255
	}
	return uint8(v)
}

func nrgbaHasAlpha(img *image.NRGBA) bool {
	b := img.Bounds()
	w, h := b.Dx(), b.Dy()
	for y := 0; y < h; y++ {
		off := y*img.Stride + 3
		for x := 0; x < w; x++ {
			if img.Pix[off] != 255 {
				return true
			}
			off += 4
		}
	}
	return false
}

// parseJPEGExifOrientation scans JPEG APP1 segments for TIFF IFD0 tag 0x0112 (Orientation).
func parseJPEGExifOrientation(raw []byte) int {
	if len(raw) < 4 || raw[0] != 0xff || raw[1] != 0xd8 {
		return 1
	}
	pos := 2
	for pos+4 <= len(raw) {
		if raw[pos] != 0xff {
			return 1
		}
		for pos < len(raw) && raw[pos] == 0xff {
			pos++
		}
		if pos >= len(raw) {
			return 1
		}
		marker := raw[pos]
		pos++
		if marker == 0xd9 || marker == 0xda { // EOI or SOS
			return 1
		}
		if marker == 0x01 || (marker >= 0xd0 && marker <= 0xd7) {
			continue
		}
		if pos+2 > len(raw) {
			return 1
		}
		segLen := int(binary.BigEndian.Uint16(raw[pos : pos+2]))
		if segLen < 2 || pos+segLen > len(raw) {
			return 1
		}
		payload := raw[pos+2 : pos+segLen]
		pos += segLen
		if marker == 0xe1 && len(payload) >= 14 && bytes.HasPrefix(payload, []byte("Exif\x00\x00")) {
			if orient := parseTIFFOrientation(payload[6:]); orient >= 1 && orient <= 8 {
				return orient
			}
		}
	}
	return 1
}

func parseTIFFOrientation(tiff []byte) int {
	if len(tiff) < 8 {
		return 1
	}
	var order binary.ByteOrder
	switch string(tiff[0:2]) {
	case "II":
		order = binary.LittleEndian
	case "MM":
		order = binary.BigEndian
	default:
		return 1
	}
	if order.Uint16(tiff[2:4]) != 42 {
		return 1
	}
	ifdOff := int(order.Uint32(tiff[4:8]))
	if ifdOff < 8 || ifdOff+2 > len(tiff) {
		return 1
	}
	numEntries := int(order.Uint16(tiff[ifdOff : ifdOff+2]))
	off := ifdOff + 2
	for i := 0; i < numEntries && off+12 <= len(tiff); i++ {
		tag := order.Uint16(tiff[off : off+2])
		typ := order.Uint16(tiff[off+2 : off+4])
		cnt := order.Uint32(tiff[off+4 : off+8])
		if tag == 0x0112 && typ == 3 && cnt >= 1 {
			val := int(order.Uint16(tiff[off+8 : off+10]))
			if val >= 1 && val <= 8 {
				return val
			}
		}
		off += 12
	}
	return 1
}

func applyExifOrientation(src *image.NRGBA, orient int) *image.NRGBA {
	w := src.Bounds().Dx()
	h := src.Bounds().Dy()
	dstW, dstH := w, h
	if orient >= 5 && orient <= 8 {
		dstW, dstH = h, w
	}
	dst := image.NewNRGBA(image.Rect(0, 0, dstW, dstH))
	for y := 0; y < h; y++ {
		for x := 0; x < w; x++ {
			var dx, dy int
			switch orient {
			case 2: // flip horizontal
				dx, dy = w-1-x, y
			case 3: // rotate 180
				dx, dy = w-1-x, h-1-y
			case 4: // flip vertical
				dx, dy = x, h-1-y
			case 5: // transpose
				dx, dy = y, x
			case 6: // rotate 90 CW
				dx, dy = h-1-y, x
			case 7: // transverse
				dx, dy = h-1-y, w-1-x
			case 8: // rotate 270 CW
				dx, dy = y, w-1-x
			default:
				dx, dy = x, y
			}
			sOff := y*src.Stride + x*4
			dOff := dy*dst.Stride + dx*4
			copy(dst.Pix[dOff:dOff+4], src.Pix[sOff:sOff+4])
		}
	}
	return dst
}

func validThumbnailCacheKey(personID, rawETag string, size int) bool {
	return IsValidThumbnailSize(size) && personIDRe.MatchString(personID) && thumbETagRe.MatchString(rawETag)
}

func openThumbnailCacheDir(stateDir string, create bool) (*os.File, error) {
	if stateDir == "" {
		return nil, os.ErrNotExist
	}
	canonState, err := confined.CanonicalRoot(stateDir)
	if err != nil {
		return nil, err
	}
	stateFD, err := confined.OpenDirNoFollow(canonState)
	if err != nil {
		return nil, err
	}
	defer stateFD.Close()

	if create {
		if merr := confined.MkdirChildNoFollow(stateFD, thumbnailCacheDirName, 0o700); merr != nil && !errors.Is(merr, os.ErrExist) {
			return nil, merr
		}
	}
	return confined.OpenChildDirNoFollow(stateFD, thumbnailCacheDirName)
}

func openThumbnailPersonDir(stateDir, personID string, create bool) (*os.File, error) {
	cacheFD, err := openThumbnailCacheDir(stateDir, create)
	if err != nil {
		return nil, err
	}
	defer cacheFD.Close()

	if create {
		if merr := confined.MkdirChildNoFollow(cacheFD, personID, 0o700); merr != nil && !errors.Is(merr, os.ErrExist) {
			return nil, merr
		}
	}
	return confined.OpenChildDirNoFollow(cacheFD, personID)
}

// ReadCachedPhotoThumbnail reads a validated cached thumbnail for (personID, rawETag, size)
// from <stateDir>/photo_thumbs/<personID>/ without following symlinks or reparse points.
func ReadCachedPhotoThumbnail(stateDir, personID, rawETag string, size int) *PhotoThumbnailResult {
	if !validThumbnailCacheKey(personID, rawETag, size) {
		return nil
	}
	personFD, err := openThumbnailPersonDir(stateDir, personID, false)
	if err != nil {
		return nil
	}
	defer personFD.Close()

	formats := []struct {
		ext       string
		mediaType string
	}{
		{".jpg", "image/jpeg"},
		{".png", "image/png"},
	}
	for _, fm := range formats {
		name := fmt.Sprintf("%s-%d%s", rawETag, size, fm.ext)
		meta, serr := confined.StatChildNoFollow(personFD, name)
		if serr != nil || meta.IsSymlink || !meta.IsRegular || meta.Size <= 0 || meta.Size > MaxThumbnailBytes {
			continue
		}
		f, oerr := confined.OpenChildFileNoFollow(personFD, name, false)
		if oerr != nil {
			continue
		}
		om, merr := confined.FileHandleMeta(f)
		if merr != nil || !om.IsRegular || om.Size <= 0 || om.Size > MaxThumbnailBytes {
			_ = f.Close()
			continue
		}
		data, rerr := io.ReadAll(io.LimitReader(f, MaxThumbnailBytes+1))
		_ = f.Close()
		if rerr != nil || len(data) == 0 || len(data) > MaxThumbnailBytes {
			continue
		}
		sniffLen := len(data)
		if sniffLen > PhotoSniffBytes {
			sniffLen = PhotoSniffBytes
		}
		if SniffImageType(data[:sniffLen]) != fm.mediaType {
			continue
		}
		return &PhotoThumbnailResult{
			Data:      data,
			MediaType: fm.mediaType,
		}
	}
	return nil
}

// WriteCachedPhotoThumbnail atomically writes thumb into <stateDir>/photo_thumbs/<personID>/
// with mode 0600 and prunes stale thumbnails for older ETags of the same person.
func WriteCachedPhotoThumbnail(stateDir, personID, rawETag string, size int, thumb *PhotoThumbnailResult) {
	if thumb == nil || !validThumbnailCacheKey(personID, rawETag, size) {
		return
	}
	if len(thumb.Data) == 0 || len(thumb.Data) > MaxThumbnailBytes {
		return
	}
	var ext string
	switch thumb.MediaType {
	case "image/jpeg":
		ext = ".jpg"
	case "image/png":
		ext = ".png"
	default:
		return
	}
	personFD, err := openThumbnailPersonDir(stateDir, personID, true)
	if err != nil {
		return
	}
	defer personFD.Close()

	target := fmt.Sprintf("%s-%d%s", rawETag, size, ext)
	if werr := confined.WriteFileAtomicInDir(personFD, target, thumb.Data, 0o600); werr != nil {
		return
	}
	prunePersonThumbnails(personFD, rawETag, time.Now().Add(-staleThumbnailTmpAge))
}

func prunePersonThumbnails(personFD *os.File, keepETag string, staleTmpBefore time.Time) {
	names, _, err := readDirNamesBounded(context.Background(), personFD, MaxEntries)
	if err != nil {
		return
	}
	keepPrefix := ""
	if keepETag != "" {
		keepPrefix = keepETag + "-"
	}
	for _, name := range names {
		isTmp := thumbTmpNameRe.MatchString(name)
		if !isTmp {
			if !thumbCacheNameRe.MatchString(name) {
				continue
			}
			if keepPrefix != "" && strings.HasPrefix(name, keepPrefix) {
				continue
			}
		}
		meta, serr := confined.StatChildNoFollow(personFD, name)
		if serr != nil || meta.IsSymlink || !meta.IsRegular {
			continue
		}
		if isTmp && !staleTmpBefore.IsZero() && time.Unix(0, meta.MtimeNs).After(staleTmpBefore) {
			continue
		}
		_ = confined.UnlinkChildNoFollow(personFD, name)
	}
}

// InvalidatePersonPhotoThumbnails removes all cached thumbnails for personID inside stateDir.
func InvalidatePersonPhotoThumbnails(stateDir, personID string) {
	if stateDir == "" || !personIDRe.MatchString(personID) {
		return
	}
	cacheFD, err := openThumbnailCacheDir(stateDir, false)
	if err != nil {
		return
	}
	defer cacheFD.Close()

	personFD, err := confined.OpenChildDirNoFollow(cacheFD, personID)
	if err != nil {
		return
	}
	prunePersonThumbnails(personFD, "", time.Time{})
	_ = personFD.Close()
	_ = confined.RemoveDirChildNoFollow(cacheFD, personID)
}
