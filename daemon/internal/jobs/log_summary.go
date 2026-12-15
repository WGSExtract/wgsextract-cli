package jobs

import (
	"bytes"
	"errors"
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
	// Full ECMA-48 CSI (parameter bytes 0x30-0x3F [0-?], intermediate 0x20-0x2F, final 0x40-0x7E)
	// plus OSC sequences terminated by BEL or ST.
	ansiEscapePattern = regexp.MustCompile(`\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)`)
	isoNotePrefix     = regexp.MustCompile(`^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}) WGS Extract: `)
	recognizedErrLine = regexp.MustCompile(
		`^(?:[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Exit|Interrupt|Warning|Failure)\s*:|(?i:fatal|error|panic|segmentation fault|bus error|killed|out of memory|cannot execute|exec format error|no such file or directory|permission denied|abort(?:ed)?|illegal instruction|stack overflow)\b)`,
	)
	urlPattern                 = regexp.MustCompile(`(?i)\b(?:https?|ftps?|s3|gs)://[^\s'"<>()]+`)
	fileURIPattern             = regexp.MustCompile(`(?i)\bfile://[^\s'"<>()]+`)
	authHeaderPattern          = regexp.MustCompile(`(?i)\b(?:authorization\s*[:=]\s*)?(?:bearer|basic|token)\s+(?:'[^']*'|"[^"]*"|\S+)`)
	authHeaderAnySchemePattern = regexp.MustCompile(`(?i)\bauthorization\s*[:=]\s*.+$`)
	secretAssignPattern        = regexp.MustCompile(`(?i)\b([A-Za-z0-9_.-]*(?:token|secret|password|passwd|pwd|api[_-]?key|access[_-]?key|private[_-]?key|auth(?:orization)?|cookie|credential|session)[A-Za-z0-9_.-]*)\s*([=:])\s*(?:'[^']*'|"[^"]*"|\S+)`)
	singleQuotedPathPattern    = regexp.MustCompile(`'(?:/[^']+|[A-Za-z]:[\\/][^']+|\\\\[^']+|~/[^']*)'`)
	doubleQuotedPathPattern    = regexp.MustCompile(`"(?:/[^"]+|[A-Za-z]:[\\/][^"]+|\\\\[^"]+|~/[^"]*)"`)
	windowsUNCPattern          = regexp.MustCompile(`\\\\[A-Za-z0-9._-]+\\[^\r\n]+`)
	windowsDrivePattern        = regexp.MustCompile(`\b[A-Za-z]:[\\/][^\r\n]+`)
	tildePathPattern           = regexp.MustCompile(`(^|[\s'"(\[=:])(~/[^\r\n]*)`)
	posixAbsPathPattern        = regexp.MustCompile(`(^|[\s'"(\[=:])(/[^\r\n]*)`)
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
	"WGS Extract: log output truncated",
	"WGS Extract: log truncated",
}

// ExtractLogErrorSummary reads at most the last 16 KiB of logPath (refusing symlinks
// via a confined *os.Root) and returns a scrubbed summary of the last recognized
// error/exception line bounded to 240 bytes, or "" if none is found.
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
// in a single bounded read without following symlinks, and returns a scrubbed summary
// of the last recognized error/exception line bounded to 240 bytes, or "" if none is found.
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
		if _, err := f.Seek(start, io.SeekStart); err != nil {
			return ""
		}
	}

	readCap := maxLogErrorSummaryReadBytes
	if size-start < int64(readCap) {
		readCap = int(size - start)
	}
	buf := make([]byte, readCap)
	n, err := io.ReadFull(f, buf)
	if err != nil && !errors.Is(err, io.EOF) && !errors.Is(err, io.ErrUnexpectedEOF) {
		return ""
	}
	data := buf[:n]
	if len(data) == 0 {
		return ""
	}
	if start > 0 {
		// Always discard any partial first line when seeking mid-file.
		idx := bytes.IndexByte(data, '\n')
		if idx < 0 || idx+1 >= len(data) {
			return ""
		}
		data = data[idx+1:]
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
		if line == "" || isBoilerplateLogLine(line) || !recognizedErrLine.MatchString(line) {
			continue
		}
		scrubbed := scrubLogSummaryLine(line)
		if scrubbed == "" {
			continue
		}
		return truncateLogSummaryLine(scrubbed, maxLogErrorSummaryBytes)
	}
	return ""
}

func scrubLogSummaryLine(line string) string {
	s := fileURIPattern.ReplaceAllString(line, "[path]")
	s = urlPattern.ReplaceAllString(s, "[url]")
	s = authHeaderPattern.ReplaceAllString(s, "[redacted]")
	s = authHeaderAnySchemePattern.ReplaceAllString(s, "Authorization: [redacted]")
	s = secretAssignPattern.ReplaceAllString(s, "${1}${2}[redacted]")
	s = singleQuotedPathPattern.ReplaceAllString(s, "'[path]'")
	s = doubleQuotedPathPattern.ReplaceAllString(s, `"[path]"`)
	s = windowsUNCPattern.ReplaceAllString(s, "[path]")
	s = windowsDrivePattern.ReplaceAllString(s, "[path]")
	s = tildePathPattern.ReplaceAllString(s, "${1}[path]")
	s = posixAbsPathPattern.ReplaceAllStringFunc(s, func(match string) string {
		if strings.HasPrefix(match, "://") {
			return match
		}
		if len(match) > 0 && match[0] != '/' {
			return match[:1] + "[path]"
		}
		return "[path]"
	})
	return strings.TrimSpace(s)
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
