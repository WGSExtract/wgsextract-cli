package policy

import (
	"errors"
	"fmt"
	"net/url"
	"os"
	"os/user"
	"regexp"
	"runtime"
	"strings"
	"unicode"
)

const trimmedProblemReportMarker = "\n[... trimmed ...]\n"
const problemReportTrimHeadRunes = 400

// ErrInvalidProblemReportURL is returned when a setup problem-report target violates the GitHub issues allowlist.
var ErrInvalidProblemReportURL = errors.New("problem report URL is not an allowed GitHub new-issue form")

// SetupProblemReportSpec configures the destination GitHub new-issue form and details field name.
type SetupProblemReportSpec struct {
	URL   string
	Field string
}

// SetupProblem is the unredacted setup failure title and diagnostic text supplied by the caller.
type SetupProblem struct {
	Title   string
	Details string
}

// SetupProblemReportEnvironment provides host context used for report headers and privacy redaction.
type SetupProblemReportEnvironment struct {
	AppVersion    string
	BundleVersion string
	Platform      string
	Home          string
	User          string
}

// DefaultSetupProblemReportEnvironment collects local environment metadata strictly offline.
func DefaultSetupProblemReportEnvironment(appVersion, bundleVersion string) SetupProblemReportEnvironment {
	home, _ := os.UserHomeDir()
	username := ""
	if currentUser, err := user.Current(); err == nil {
		username = currentUser.Username
		// Strip Windows DOMAIN\user prefix so the bare username is redacted too.
		if idx := strings.LastIndexAny(username, `\/`); idx >= 0 && idx+1 < len(username) {
			username = username[idx+1:]
		}
	}
	return SetupProblemReportEnvironment{
		AppVersion:    appVersion,
		BundleVersion: bundleVersion,
		Platform:      fmt.Sprintf("%s %s", runtime.GOOS, runtime.GOARCH),
		Home:          home,
		User:          username,
	}
}

// ValidateProblemReportBaseURL enforces strict https://github.com/<owner>/<repo>/issues/new allowlist rules
// from privacy_redaction.problem_report (closing Go's live URL-allowlist drift).
func (p *ResolvedPolicy) ValidateProblemReportBaseURL(raw string) (*url.URL, bool) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil, false
	}
	parsed, err := url.Parse(trimmed)
	if err != nil {
		return nil, false
	}
	pr := p.PrivacyRedaction.ProblemReport
	if !strings.EqualFold(parsed.Scheme, pr.AllowedURLScheme) ||
		!strings.EqualFold(parsed.Hostname(), pr.AllowedURLHost) ||
		parsed.User != nil ||
		parsed.Port() != "" ||
		parsed.Fragment != "" {
		return nil, false
	}
	pathRe, err := regexp.Compile(pr.AllowedURLPathRegex)
	if err != nil || !pathRe.MatchString(parsed.Path) {
		return nil, false
	}
	return parsed, true
}

func isWordRune(r rune) bool {
	return unicode.IsLetter(r) || unicode.IsNumber(r) || r == '_'
}

func replaceSubstringFold(text, target, replacement string) string {
	if text == "" || target == "" {
		return text
	}
	textRunes := []rune(text)
	targetRunes := []rune(target)
	tLen := len(targetRunes)
	if tLen == 0 || len(textRunes) < tLen {
		return text
	}
	var out strings.Builder
	out.Grow(len(text))
	for i := 0; i < len(textRunes); {
		if i+tLen <= len(textRunes) && strings.EqualFold(string(textRunes[i:i+tLen]), target) {
			out.WriteString(replacement)
			i += tLen
		} else {
			out.WriteRune(textRunes[i])
			i++
		}
	}
	return out.String()
}

func replaceWholeWordFold(text, word, replacement string) string {
	if text == "" || word == "" {
		return text
	}
	textRunes := []rune(text)
	wordRunes := []rune(word)
	wLen := len(wordRunes)
	if wLen == 0 || len(textRunes) < wLen {
		return text
	}
	var out strings.Builder
	out.Grow(len(text))
	for i := 0; i < len(textRunes); {
		if i+wLen <= len(textRunes) {
			leftBoundary := i == 0 || !isWordRune(textRunes[i-1])
			rightBoundary := i+wLen == len(textRunes) || !isWordRune(textRunes[i+wLen])
			if leftBoundary && rightBoundary && strings.EqualFold(string(textRunes[i:i+wLen]), word) {
				out.WriteString(replacement)
				i += wLen
				continue
			}
		}
		out.WriteRune(textRunes[i])
		i++
	}
	return out.String()
}

// RedactProblemReportText removes home-directory paths ("~") and whole-word usernames ("<user>")
// according to privacy_redaction.problem_report, matching gui/app/web/src/server/setup-problem-report.ts.
func (p *ResolvedPolicy) RedactProblemReportText(text string, env SetupProblemReportEnvironment) string {
	pr := p.PrivacyRedaction.ProblemReport
	result := text
	if pr.RedactHomeDir && env.Home != "" {
		seen := make(map[string]struct{}, 3)
		variants := make([]string, 0, 3)
		for _, candidate := range []string{
			env.Home,
			strings.ReplaceAll(env.Home, `\`, "/"),
			strings.ReplaceAll(env.Home, "/", `\`),
		} {
			if candidate == "" {
				continue
			}
			if _, exists := seen[candidate]; !exists {
				seen[candidate] = struct{}{}
				variants = append(variants, candidate)
			}
		}
		for _, variant := range variants {
			result = replaceSubstringFold(result, variant, "~")
		}
	}
	if pr.RedactUsername && len([]rune(env.User)) >= pr.MinUsernameLength {
		result = replaceWholeWordFold(result, env.User, "<user>")
	}
	return result
}

func truncateRunes(s string, maxRunes int) string {
	if maxRunes <= 0 {
		return ""
	}
	runes := []rune(s)
	if len(runes) <= maxRunes {
		return s
	}
	return string(runes[:maxRunes])
}

// BuildSetupProblemReportURL builds a redacted, length-capped GitHub new-issue URL matching
// Node's setupProblemReportURL and enforcing all privacy_redaction.problem_report caps.
func (p *ResolvedPolicy) BuildSetupProblemReportURL(
	spec SetupProblemReportSpec,
	problem SetupProblem,
	env SetupProblemReportEnvironment,
) (*url.URL, bool) {
	base, ok := p.ValidateProblemReportBaseURL(spec.URL)
	if !ok {
		return nil, false
	}
	pr := p.PrivacyRedaction.ProblemReport
	title := truncateRunes(p.RedactProblemReportText(problem.Title, env), pr.MaxTitleLength)

	appVersion := env.AppVersion
	if appVersion == "" {
		appVersion = "unknown"
	}
	bundleVersion := env.BundleVersion
	if bundleVersion == "" {
		bundleVersion = "unknown"
	}
	platform := env.Platform
	if platform == "" {
		platform = "unknown"
	}
	header := strings.Join([]string{
		"App version: " + appVersion,
		"Bundle version: " + bundleVersion,
		"System: " + platform,
		"",
	}, "\n")

	details := p.RedactProblemReportText(problem.Details, env)
	field := strings.TrimSpace(spec.Field)
	if field == "" {
		field = "body"
	}

	buildLink := func(bodyText string) *url.URL {
		cloned := *base
		q := base.Query()
		q.Set("title", title)
		q.Set(field, header+bodyText)
		cloned.RawQuery = q.Encode()
		return &cloned
	}

	full := buildLink(details)
	if len(full.String()) <= pr.MaxURLLength {
		return full, true
	}

	// The end of setup output usually explains the failure, so trim the middle first.
	detailRunes := []rune(details)
	headLen := problemReportTrimHeadRunes
	if headLen > len(detailRunes) {
		headLen = len(detailRunes)
	}
	head := string(detailRunes[:headLen])
	for tail := len(detailRunes) - headLen; tail > 0; tail = (tail * 8) / 10 {
		candidate := buildLink(head + trimmedProblemReportMarker + string(detailRunes[len(detailRunes)-tail:]))
		if len(candidate.String()) <= pr.MaxURLLength {
			return candidate, true
		}
		if tail == 1 {
			break
		}
	}
	fallback := buildLink(strings.TrimSpace(trimmedProblemReportMarker))
	if len(fallback.String()) <= pr.MaxURLLength {
		return fallback, true
	}
	// Even with minimal body, keep title + body strictly under MaxURLLength.
	minimal := buildLink("")
	return minimal, len(minimal.String()) <= pr.MaxURLLength
}

// AuthorizeAndBuildSetupProblemReportURL enforces the policy-configured network activity
// ("external") before validating, redacting, and building the GitHub new-issue URL.
func (p *ResolvedPolicy) AuthorizeAndBuildSetupProblemReportURL(
	settings NetworkSettings,
	spec SetupProblemReportSpec,
	problem SetupProblem,
	env SetupProblemReportEnvironment,
) (*url.URL, error) {
	activity := NetworkActivity(p.PrivacyRedaction.ProblemReport.RequireNetworkActivity)
	if activity == "" {
		activity = NetworkActivityExternal
	}
	if err := p.RequireNetworkActivity(settings, activity); err != nil {
		return nil, err
	}
	built, ok := p.BuildSetupProblemReportURL(spec, problem, env)
	if !ok {
		return nil, ErrInvalidProblemReportURL
	}
	return built, nil
}
