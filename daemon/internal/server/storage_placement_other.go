//go:build !linux && !darwin && !windows

package server

import (
	"context"
	"path"
	"strings"
)

func classifyStoragePathsPlatform(_ context.Context, paths []string) ([]string, error) {
	out := make([]string, len(paths))
	for i, raw := range paths {
		expanded := expandHomePath(raw)
		clean := path.Clean("/" + strings.TrimLeft(expanded, "/"))
		parts := strings.Split(strings.TrimPrefix(clean, "/"), "/")
		if isCloudPathParts(parts) {
			out[i] = "cloud"
		}
	}
	return out, nil
}
