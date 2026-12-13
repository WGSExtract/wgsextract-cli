package jobserver

import (
	"regexp"
	"strings"
)

const redactedToken = "[REDACTED]"

var (
	stderrTokenLineRe = regexp.MustCompile(`(?i)(\bToken:\s*)(\S+)`)
	bearerHeaderRe    = regexp.MustCompile(`(?i)(\bBearer\s+)([A-Za-z0-9._~+/=-]{8,})`)
	jsonTokenFieldRe  = regexp.MustCompile(`("token"\s*:\s*")([^"]+)(")`)
)

// ScrubToken removes secret bearer tokens from captured logs, stderr snippets, and error messages.
func ScrubToken(text string, tokens ...string) string {
	if text == "" {
		return ""
	}
	out := text
	for _, tok := range tokens {
		if tok != "" {
			out = strings.ReplaceAll(out, tok, redactedToken)
		}
	}
	out = stderrTokenLineRe.ReplaceAllString(out, "${1}"+redactedToken)
	out = bearerHeaderRe.ReplaceAllString(out, "${1}"+redactedToken)
	out = jsonTokenFieldRe.ReplaceAllString(out, "${1}"+redactedToken+"${3}")
	return out
}
