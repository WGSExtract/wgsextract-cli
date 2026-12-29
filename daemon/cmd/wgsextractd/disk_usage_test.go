package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestDiskUsageBridge(t *testing.T) {
	root := t.TempDir()
	file := filepath.Join(root, "data")
	if err := os.WriteFile(file, []byte("1234567"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Link(file, filepath.Join(root, "alias")); err != nil {
		t.Fatal(err)
	}
	input, err := json.Marshal(map[string]any{"root": root})
	if err != nil {
		t.Fatal(err)
	}
	var output bytes.Buffer
	if err := runDiskUsage(bytes.NewReader(input), &output); err != nil {
		t.Fatal(err)
	}
	var result struct {
		Bytes         int64
		HardlinkSizes map[string]int64
	}
	if err := json.Unmarshal(output.Bytes(), &result); err != nil {
		t.Fatal(err)
	}
	if result.Bytes != 7 || len(result.HardlinkSizes) != 1 {
		t.Fatalf("unexpected usage: %+v", result)
	}
	for key, size := range result.HardlinkSizes {
		if !strings.Contains(key, ":") || size != 7 {
			t.Fatalf("invalid identity %q: %d", key, size)
		}
	}
}

func TestDiskUsageBridgeRejectsFailedRequests(t *testing.T) {
	for _, input := range []string{`{`, `{}`, `{"root":"."} {}`} {
		var output bytes.Buffer
		if err := runDiskUsage(strings.NewReader(input), &output); err == nil {
			t.Fatalf("accepted %q", input)
		}
		if output.Len() != 0 {
			t.Fatalf("partial result for failed request: %s", output.String())
		}
	}
}
