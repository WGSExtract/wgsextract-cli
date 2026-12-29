package jobs

import (
	"bufio"
	"io"
	"log"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobserver"
)

const (
	maxPreflightStderrRecordBytes = 4 << 10
	maxPreflightStderrRecords     = 16
	maxPreflightStderrWindowLogs  = 32
	preflightStderrWindow         = time.Minute
	preflightLookupStderrPrefix   = "preflight lookup: "
)

// preflightStderrRate is shared by all warm workers and one-shot invocations of
// an evaluator. Each window allows 32 log records and one rate-limit notice.
type preflightStderrRate struct {
	mu      sync.Mutex
	start   time.Time
	records int
}

func (r *preflightStderrRate) log(source, detail string) {
	r.mu.Lock()
	now := time.Now()
	if now.Sub(r.start) >= preflightStderrWindow {
		r.start = now
		r.records = 0
	}
	if r.records > maxPreflightStderrWindowLogs {
		r.mu.Unlock()
		return
	}
	r.records++
	suppressed := r.records > maxPreflightStderrWindowLogs
	r.mu.Unlock()

	if suppressed {
		log.Print("wgsextractd: Python preflight stderr: further diagnostics suppressed (evaluator rate limit)")
	} else {
		log.Printf("wgsextractd: Python preflight %s stderr: %s", source, detail)
	}
}

// drainPreflightStderr logs up to 16 scrubbed lookup summaries and a notice per
// process. Incomplete and oversized lines are discarded whole. Keep draining
// after the quota so stderr cannot block readiness or a response.
func (e *PythonPreflightEvaluator) drainPreflightStderr(src io.Reader, source string) {
	r := bufio.NewReaderSize(src, maxPreflightStderrRecordBytes)
	discardLine := false
	for records := 0; ; {
		line, err := r.ReadSlice('\n')
		if err == bufio.ErrBufferFull {
			discardLine = true
			continue
		}
		if err != nil {
			return
		}
		if discardLine {
			discardLine = false
			continue
		}
		diagnostic, ok := strings.CutPrefix(string(line), preflightLookupStderrPrefix)
		if !ok {
			continue
		}
		detail := scrubLogSummaryLine(jobserver.ScrubToken(cleanLogSummaryLine(diagnostic)))
		if detail == "" {
			continue
		}
		if records == maxPreflightStderrRecords {
			e.stderrRate.log(source, "further diagnostics suppressed (process quota)")
			_, _ = io.Copy(io.Discard, r)
			return
		}
		e.stderrRate.log(source, truncateLogSummaryLine(detail, maxLogErrorSummaryBytes))
		records++
	}
}
