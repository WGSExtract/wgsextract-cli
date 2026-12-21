package main

import (
	"runtime/debug"
	"testing"
)

func TestDaemonVersionFromBuildInfo(t *testing.T) {
	for _, tc := range []struct {
		name string
		info debug.BuildInfo
		want string
	}{
		{name: "release", info: debug.BuildInfo{Main: debug.Module{Version: "v0.17.2"}}, want: "v0.17.2"},
		{name: "revision", info: debug.BuildInfo{Main: debug.Module{Version: "(devel)"}, Settings: []debug.BuildSetting{{Key: "vcs.revision", Value: "508ab925acf50c69996a0a347e82f407960b25fd"}}}, want: "508ab925acf5"},
		{name: "modified revision", info: debug.BuildInfo{Settings: []debug.BuildSetting{{Key: "vcs.revision", Value: "abc123"}, {Key: "vcs.modified", Value: "true"}}}, want: "abc123-dirty"},
		{name: "no metadata", info: debug.BuildInfo{}, want: ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := daemonVersionFromBuildInfo(&tc.info); got != tc.want {
				t.Fatalf("version = %q, want %q", got, tc.want)
			}
		})
	}
}
