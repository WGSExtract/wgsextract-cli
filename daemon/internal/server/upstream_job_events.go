package server

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net/http"
	"net/url"
	"strings"
)

// readUpstreamJobEvents supplies the same event frames to Classic's action stream and
// the New UI's upstream job adapters. Without a consumer, just wait for the stream to end.
func (s *Server) readUpstreamJobEvents(ctx context.Context, ws workspaceSnapshot, jobID string, maxEventBytes int, onEvent func(eventType, payload string)) error {
	targetURL := url.URL{
		Scheme: ws.upstream.Scheme,
		Host:   ws.upstream.Host,
		Path:   "/v1/jobs/" + jobID + "/events",
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, targetURL.String(), nil)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+ws.upstreamToken)
	req.Header.Set("Accept", "text/event-stream")
	resp, err := s.upstreamClient.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4<<10))
		return nil
	}
	if onEvent == nil {
		_, err = io.Copy(io.Discard, resp.Body)
		return err
	}

	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 4096), maxEventBytes)
	eventType := ""
	var data strings.Builder
	flush := func() {
		if data.Len() > 0 {
			onEvent(eventType, data.String())
		}
		eventType = ""
		data.Reset()
	}
	for scanner.Scan() {
		line := scanner.Text()
		switch {
		case line == "":
			flush()
		case strings.HasPrefix(line, "event:"):
			eventType = strings.TrimSpace(strings.TrimPrefix(line, "event:"))
		case strings.HasPrefix(line, "data:"):
			value := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
			if data.Len()+len(value)+1 > maxEventBytes {
				return errors.New("upstream job event is too large")
			}
			if data.Len() > 0 {
				data.WriteByte('\n')
			}
			data.WriteString(value)
		}
	}
	// Older upstream servers may finish without the closing blank line.
	if err := scanner.Err(); err != nil {
		return err
	}
	flush()
	return nil
}
