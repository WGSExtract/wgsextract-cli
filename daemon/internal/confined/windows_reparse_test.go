package confined

import (
	"errors"
	"slices"
	"testing"
)

func TestIsWindowsCloudReparseTag(t *testing.T) {
	// All 16 IO_REPARSE_TAG_CLOUD .. IO_REPARSE_TAG_CLOUD_F tags must be allowed.
	for nibble := uint32(0); nibble <= 0xF; nibble++ {
		tag := winReparseTagCloudBase | (nibble << 12)
		if !isWindowsCloudReparseTag(tag) {
			t.Errorf("expected cloud tag 0x%08X to be allowed", tag)
		}
	}

	rejected := []struct {
		name string
		tag  uint32
	}{
		{"zero_unknown", 0},
		{"symlink", winReparseTagSymlink},
		{"mount_point_junction", winReparseTagMountPoint},
		{"lx_symlink_surrogate", 0xA000001D},
		{"iis_cache_surrogate", 0xA0000010},
		{"cloud_base_with_surrogate_bit", winReparseTagCloudBase | winReparseTagNameSurrogateBit},
		{"app_exec_link", 0x8000001B},
		{"projfs", 0x9000001C},
		{"wci", 0x80000018},
		{"dedup", 0x80000013},
		{"legacy_onedrive", 0x80000021},
		{"near_miss_low_bits", 0x9000001B},
		{"near_miss_high_nibble", 0x9001001A},
		{"near_miss_prefix", 0x8000001A},
	}
	for _, tc := range rejected {
		if isWindowsCloudReparseTag(tc.tag) {
			t.Errorf("%s (0x%08X): expected cloud tag check to reject", tc.name, tc.tag)
		}
	}
}

func TestClassifyWindowsFileMeta(t *testing.T) {
	const attrArchive uint32 = 0x20
	const cloudTag1 uint32 = 0x9000101A // IO_REPARSE_TAG_CLOUD_1
	const cloudTag6 uint32 = 0x9000601A // IO_REPARSE_TAG_CLOUD_6

	cases := []struct {
		name        string
		isDisk      bool
		attrs       uint32
		tag         uint32
		wantRegular bool
		wantDir     bool
		wantSymlink bool
		wantOnline  bool
	}{
		{
			name:        "plain_regular_file",
			isDisk:      true,
			attrs:       attrArchive,
			tag:         0,
			wantRegular: true,
		},
		{
			name:    "plain_directory",
			isDisk:  true,
			attrs:   winAttrDirectory,
			tag:     0,
			wantDir: true,
		},
		{
			name:        "hydrated_onedrive_cloud_file",
			isDisk:      true,
			attrs:       attrArchive | winAttrReparsePoint,
			tag:         cloudTag1,
			wantRegular: true,
		},
		{
			name:        "hydrated_onedrive_pinned_cloud_file",
			isDisk:      true,
			attrs:       attrArchive | winAttrReparsePoint,
			tag:         cloudTag6,
			wantRegular: true,
		},
		{
			name:        "online_only_cloud_file_recall_on_data",
			isDisk:      true,
			attrs:       attrArchive | winAttrReparsePoint | winAttrRecallOnData,
			tag:         winReparseTagCloudBase,
			wantRegular: true,
			wantOnline:  true,
		},
		{
			name:        "online_only_cloud_file_recall_on_open",
			isDisk:      true,
			attrs:       attrArchive | winAttrReparsePoint | winAttrRecallOnOpen,
			tag:         cloudTag1,
			wantRegular: true,
			wantOnline:  true,
		},
		{
			name:        "online_only_cloud_file_offline_attr",
			isDisk:      true,
			attrs:       attrArchive | winAttrReparsePoint | winAttrOffline,
			tag:         cloudTag1,
			wantRegular: true,
			wantOnline:  true,
		},
		{
			name:    "onedrive_cloud_directory",
			isDisk:  true,
			attrs:   winAttrDirectory | winAttrReparsePoint,
			tag:     cloudTag1,
			wantDir: true,
		},
		{
			name:    "onedrive_cloud_directory_with_offline_bit_not_online_only",
			isDisk:  true,
			attrs:   winAttrDirectory | winAttrReparsePoint | winAttrOffline,
			tag:     cloudTag1,
			wantDir: true,
		},
		{
			name:        "file_symlink_rejected",
			isDisk:      true,
			attrs:       attrArchive | winAttrReparsePoint,
			tag:         winReparseTagSymlink,
			wantSymlink: true,
		},
		{
			name:        "dir_symlink_rejected",
			isDisk:      true,
			attrs:       winAttrDirectory | winAttrReparsePoint,
			tag:         winReparseTagSymlink,
			wantSymlink: true,
		},
		{
			name:        "junction_mount_point_rejected",
			isDisk:      true,
			attrs:       winAttrDirectory | winAttrReparsePoint,
			tag:         winReparseTagMountPoint,
			wantSymlink: true,
		},
		{
			name:        "app_exec_link_rejected",
			isDisk:      true,
			attrs:       attrArchive | winAttrReparsePoint,
			tag:         0x8000001B,
			wantSymlink: true,
		},
		{
			name:        "unknown_reparse_tag_zero_fails_closed",
			isDisk:      true,
			attrs:       attrArchive | winAttrReparsePoint,
			tag:         0,
			wantSymlink: true,
		},
		{
			name:        "non_disk_handle_not_regular",
			isDisk:      false,
			attrs:       attrArchive | winAttrReparsePoint,
			tag:         cloudTag1,
			wantRegular: false,
		},
		{
			name:        "plain_offline_non_reparse_file",
			isDisk:      true,
			attrs:       attrArchive | winAttrOffline,
			tag:         0,
			wantRegular: true,
			wantOnline:  true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			gotReg, gotDir, gotSym, gotOnline := classifyWindowsFileMeta(tc.isDisk, tc.attrs, tc.tag)
			if gotReg != tc.wantRegular || gotDir != tc.wantDir || gotSym != tc.wantSymlink || gotOnline != tc.wantOnline {
				t.Fatalf(
					"classifyWindowsFileMeta(disk=%v, attrs=0x%x, tag=0x%08x) = (reg=%v, dir=%v, sym=%v, online=%v), want (reg=%v, dir=%v, sym=%v, online=%v)",
					tc.isDisk, tc.attrs, tc.tag,
					gotReg, gotDir, gotSym, gotOnline,
					tc.wantRegular, tc.wantDir, tc.wantSymlink, tc.wantOnline,
				)
			}
		})
	}
}

func TestWindowsDirReadAccessIncludesRequiredRights(t *testing.T) {
	required := []struct {
		name string
		bit  uint32
	}{
		{"SYNCHRONIZE", winNtSynchronize},
		{"FILE_LIST_DIRECTORY", winNtFileListDirectory},
		{"FILE_TRAVERSE", winNtFileTraverse},
		{"FILE_READ_ATTRIBUTES", winNtFileReadAttributes},
	}
	for _, req := range required {
		if (winNtDirReadAccess & req.bit) == 0 {
			t.Errorf("winNtDirReadAccess (0x%08x) missing required right %s (0x%08x)", winNtDirReadAccess, req.name, req.bit)
		}
	}
}

func TestParseWindowsLocalDirPath(t *testing.T) {
	valid := []struct {
		raw        string
		wantAnchor string
		wantSegs   []string
	}{
		{`D:\a\wgsextract-cli\lib`, `D:\`, []string{"a", "wgsextract-cli", "lib"}},
		{`d:/a/wgsextract-cli/mygenomes`, `d:\`, []string{"a", "wgsextract-cli", "mygenomes"}},
		{`\\?\D:\a\lib\Alice`, `D:\`, []string{"a", "lib", "Alice"}},
		{`C:\`, `C:\`, nil},
		{`C:/`, `C:\`, nil},
	}
	for _, tc := range valid {
		anchor, segs, err := parseWindowsLocalDirPath(tc.raw)
		if err != nil {
			t.Fatalf("parseWindowsLocalDirPath(%q) unexpected error: %v", tc.raw, err)
		}
		if anchor != tc.wantAnchor || !slices.Equal(segs, tc.wantSegs) {
			t.Fatalf("parseWindowsLocalDirPath(%q) = (%q, %v), want (%q, %v)", tc.raw, anchor, segs, tc.wantAnchor, tc.wantSegs)
		}
	}

	invalid := []string{
		"",
		`\\server\share\lib`,
		`\\.\PhysicalDrive0`,
		`relative\path`,
		`D:relative`,
		`D:\a\..\b`,
		`D:\a\.\b`,
		`D:\a\stream:ads`,
		"D:\\a\\bad\x00name",
		`1:\bad-drive`,
	}
	for _, raw := range invalid {
		if _, _, err := parseWindowsLocalDirPath(raw); !errors.Is(err, ErrOutsideRoot) {
			t.Fatalf("parseWindowsLocalDirPath(%q) err = %v, want ErrOutsideRoot", raw, err)
		}
	}
}
