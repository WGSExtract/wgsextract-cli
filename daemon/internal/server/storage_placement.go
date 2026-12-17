package server

import (
	"context"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func expandHomePath(p string) string {
	return library.ExpandHomePath(p)
}

// ClassifyStoragePaths classifies each path as "", "cloud", or "network" using the
// cross-platform heuristics from src/wgsextract_cli/core/storage_placement.py without
// traversing or hydrating the selected directories.
func ClassifyStoragePaths(ctx context.Context, paths []string) ([]string, error) {
	return library.ClassifyStoragePaths(ctx, paths)
}
