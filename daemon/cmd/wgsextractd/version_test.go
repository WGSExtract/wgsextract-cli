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
		{name: "zero pseudo version", info: debug.BuildInfo{Main: debug.Module{Version: "v0.0.0-20261220000000-508ab925acf5"}, Settings: []debug.BuildSetting{{Key: "vcs.revision", Value: "508ab925acf50c69996a0a347e82f407960b25fd"}}}, want: "508ab925acf5"},
		{name: "tagged pseudo version", info: debug.BuildInfo{Main: debug.Module{Version: "v1.2.4-0.20261220000000-508ab925acf5+incompatible"}, Settings: []debug.BuildSetting{{Key: "vcs.revision", Value: "508ab925acf50c69996a0a347e82f407960b25fd"}}}, want: "508ab925acf5"},
		{name: "prerelease pseudo version", info: debug.BuildInfo{Main: debug.Module{Version: "v1.2.3-rc.1.0.20261220000000-508ab925acf5"}, Settings: []debug.BuildSetting{{Key: "vcs.revision", Value: "508ab925acf50c69996a0a347e82f407960b25fd"}}}, want: "508ab925acf5"},
		{name: "dirty tagged pseudo version", info: debug.BuildInfo{Main: debug.Module{Version: "v1.2.4-0.20261220000000-508ab925acf5+dirty"}, Settings: []debug.BuildSetting{{Key: "vcs.revision", Value: "508ab925acf50c69996a0a347e82f407960b25fd"}, {Key: "vcs.modified", Value: "true"}}}, want: "508ab925acf5-dirty"},
		{name: "dirty incompatible pseudo version", info: debug.BuildInfo{Main: debug.Module{Version: "v1.2.4-0.20261220000000-508ab925acf5+incompatible.dirty"}, Settings: []debug.BuildSetting{{Key: "vcs.revision", Value: "508ab925acf50c69996a0a347e82f407960b25fd"}, {Key: "vcs.modified", Value: "true"}}}, want: "508ab925acf5-dirty"},
		{name: "release candidate", info: debug.BuildInfo{Main: debug.Module{Version: "v0.17.2-rc.1"}}, want: "v0.17.2-rc.1"},
		{name: "pseudo without revision", info: debug.BuildInfo{Main: debug.Module{Version: "v0.0.0-20261220000000-508ab925acf5"}}, want: ""},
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

func TestDaemonBuildVersionUsesReleaseOverride(t *testing.T) {
	previous := releaseVersion
	t.Cleanup(func() { releaseVersion = previous })
	releaseVersion = "0.17.2"
	if got := daemonBuildVersion(); got != releaseVersion {
		t.Fatalf("version = %q, want %q", got, releaseVersion)
	}
}
