package main

import (
	"encoding/json"
	"fmt"
	"io"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/classic"
)

// runDiskUsage is an offline, one-root request: no listener, settings or network.
// Identity keys stay strings all the way to Node (including 128-bit Windows IDs).
func runDiskUsage(input io.Reader, output io.Writer) error {
	var request struct {
		Root         string   `json:"root"`
		ExcludePaths []string `json:"excludePaths"`
	}
	decoder := json.NewDecoder(io.LimitReader(input, classic.MaxTransformInputBytes+1))
	if err := decoder.Decode(&request); err != nil {
		return err
	}
	var extra any
	if err := decoder.Decode(&extra); err != io.EOF {
		return fmt.Errorf("expected one disk-usage request")
	}
	bytes, links, err := classic.MeasureDirectoryBytes(request.Root, request.ExcludePaths)
	if err != nil {
		return err
	}
	return json.NewEncoder(output).Encode(struct {
		Bytes         int64            `json:"bytes"`
		HardlinkSizes map[string]int64 `json:"hardlinkSizes"`
	}{bytes, links})
}
