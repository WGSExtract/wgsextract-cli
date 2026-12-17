//go:build linux

package library

import (
	"context"
	"os"
	"path"
	"regexp"
	"strconv"
	"strings"
)

var octalEscapeRe = regexp.MustCompile(`\\([0-7]{3})`)

func unescapeMountPath(raw string) string {
	return octalEscapeRe.ReplaceAllStringFunc(raw, func(m string) string {
		n, err := strconv.ParseUint(m[1:], 8, 8)
		if err != nil {
			return m
		}
		return string([]byte{byte(n)})
	})
}

func readLinuxMountTypes() map[string]string {
	mounts := make(map[string]string)
	data, err := os.ReadFile("/proc/self/mountinfo")
	if err != nil {
		return mounts
	}
	for _, line := range strings.Split(string(data), "\n") {
		prefix, suffix, ok := strings.Cut(line, " - ")
		if !ok {
			continue
		}
		fields := strings.Fields(prefix)
		fsFields := strings.SplitN(suffix, " ", 3)
		if len(fields) < 6 || len(fsFields) < 3 {
			continue
		}
		fstype := fsFields[0]
		options := fsFields[2]
		target := unescapeMountPath(fields[4])
		if strings.HasPrefix(target, "/") && fstype != "" && options != "" {
			mounts[path.Clean(target)] = fstype
		}
	}
	return mounts
}

func mountFSTypeForPosixPath(cleanPath string, mounts map[string]string) string {
	cur := path.Clean("/" + strings.TrimLeft(cleanPath, "/"))
	for {
		if fs, ok := mounts[cur]; ok {
			return fs
		}
		parent := path.Dir(cur)
		if parent == cur {
			break
		}
		cur = parent
	}
	return ""
}

func newStorageClassifierPlatform(_ context.Context) (*StorageClassifier, error) {
	return &StorageClassifier{mounts: readLinuxMountTypes()}, nil
}

func (c *StorageClassifier) classifyPlatform(raw string) string {
	expanded := ExpandHomePath(raw)
	clean := path.Clean("/" + strings.TrimLeft(expanded, "/"))
	parts := strings.Split(strings.TrimPrefix(clean, "/"), "/")
	if isCloudPathParts(parts) {
		return "cloud"
	}
	fs := mountFSTypeForPosixPath(clean, c.mounts)
	if _, ok := storageNetworkFS[fs]; ok {
		return "network"
	}
	if _, ok := storageCloudFS[fs]; ok {
		return "cloud"
	}
	return ""
}
