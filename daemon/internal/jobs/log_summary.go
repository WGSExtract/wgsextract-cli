package jobs

import (
	"bytes"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"unicode"
)

const (
	// maxLogErrorSummaryReadBytes bounds how much of a job log tail we inspect
	// when summarizing an unexpected worker exit.
	maxLogErrorSummaryReadBytes = 16 * 1024
	// maxLogErrorSummaryBytes bounds the returned error summary length.
	maxLogErrorSummaryBytes = 240
)

var (
	ansiEscapePattern = regexp.MustCompile(`\x1b\[[0-9;?]*[ -/]*[@-~]`)
	isoNotePrefix     = regexp.MustCompile(`^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z WGS Extract: `)
)

var boilerplateLogPrefixes = []string{
	"Job:",
	"Operation:",
	"Origin:",
	"Library context:",
	"Input:",
	"Command:",
	"Started:",
	"Finished:",
	"Status:",
	"Traceback (most recent call last):",
	"During handling of the above exception, another exception occurred:",
	"The above exception was the direct cause of the following exception:",
	`File "`,
	"WGS Extract: The worker exited",
	"WGS Extract: The worker stopped",
	"WGS Extract: The worker was killed",
	"WGS Extract: Stopped by",
	"WGS Extract: Stopped on request",
	"WGS Extract: omitted oversized",
	"WGS Extract: log truncated",
}

// ExtractLogErrorSummary reads at most the last 16 KiB of logPath (refusing symlinks
// via a confined *os.Root) and returns the last meaningful error/exception line
// bounded to 240 bytes, or "" if no actionable trailing line exists.
func ExtractLogErrorSummary(logPath string) string {
	if logPath == "" {
		return ""
	}
	root, err := openConfinedJobsRoot(filepath.Dir(logPath))
	if err != nil {
		return ""
	}
	defer root.Close()
	return ExtractLogErrorSummaryInRoot(root, filepath.Base(logPath))
}

// ExtractLogErrorSummaryInRoot reads at most the last 16 KiB of name inside root
// without following symlinks and returns the last meaningful error/exception line
// bounded to 240 bytes, or "" if none is found.
func ExtractLogErrorSummaryInRoot(root *os.Root, name string) string {
	if root == nil || name == "" {
		return ""
	}
	f, info, err := OpenJobLogInRoot(root, name)
	if err != nil || f == nil {
		return ""
	}
	defer f.Close()

	size := info.Size()
	if size <= 0 {
		return ""
	}

	var start int64
	if size > maxLogErrorSummaryReadBytes {
		start = size - maxLogErrorSummaryReadBytes
	}
	if start > 0 {
		if _, err := f.Seek(start, io.SeekStart); err != nil {
			return ""
		}
		// Advance past any partial UTF-8 continuation bytes when seeking mid-file.
		var one [1]byte
		for i := 0; i < 3; i++ {
			n, rerr := f.Read(one[:])
			if n == 0 || rerr != nil || (one[0]&0xC0) != 0x80 {
				break
			}
			start++
		}
		if _, err := f.Seek(start, io.SeekStart); err != nil {
			return ""
		}
	}

	data, err := io.ReadAll(io.LimitReader(f, maxLogErrorSummaryReadBytes))
	if err != nil || len(data) == 0 {
		return ""
	}
	if start > 0 {
		if idx := bytes.IndexByte(data, '\n'); idx >= 0 && idx+1 < len(data) {
			data = data[idx+1:]
		}
	}
	return extractLogErrorSummaryFromBytes(data)
}

func extractLogErrorSummaryFromBytes(data []byte) string {
	if len(data) == 0 {
		return ""
	}
	normalized := strings.ReplaceAll(string(data), "\r\n", "\n")
	normalized = strings.ReplaceAll(normalized, "\r", "\n")
	lines := strings.Split(normalized, "\n")

	for i := len(lines) - 1; i >= 0; i-- {
		line := cleanLogSummaryLine(lines[i])
		if line == "" || isBoilerplateLogLine(line) {
			continue
		}
		return truncateLogSummaryLine(line, maxLogErrorSummaryBytes)
	}
	return ""
}

func cleanLogSummaryLine(raw string) string {
	cleaned := ansiEscapePattern.ReplaceAllString(raw, "")
	var b strings.Builder
	b.Grow(len(cleaned))
	prevSpace := false
	for _, r := range cleaned {
		if r == unicode.ReplacementChar {
			continue
		}
		if unicode.IsControl(r) || unicode.IsSpace(r) {
			if !prevSpace {
				b.WriteByte(' ')
				prevSpace = true
			}
			continue
		}
		b.WriteRune(r)
		prevSpace = false
	}
	return strings.TrimSpace(b.String())
}

func isBoilerplateLogLine(line string) bool {
	if isoNotePrefix.MatchString(line) {
		return true
	}
	for _, prefix := range boilerplateLogPrefixes {
		if strings.HasPrefix(line, prefix) {
			return true
		}
	}
	return isTracebackMarkerLine(line)
}

func isTracebackMarkerLine(line string) bool {
	hasMarker := false
	for _, r := range line {
		switch r {
		case ' ', '^', '~', '-', '=':
			if r != ' ' {
				hasMarker = true
			}
		default:
			return false
		}
	}
	return hasMarker
}

func truncateLogSummaryLine(line string, maxBytes int) string {
	if len(line) <= maxBytes {
		return line
	}
	if maxBytes <= 3 {
		return line[:safeUTF8Cut([]byte(line), maxBytes)]
	}
	cut := safeUTF8Cut([]byte(line), maxBytes-3)
	return strings.TrimRight(line[:cut], " ") + "..."
}
