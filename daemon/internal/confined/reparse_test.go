package confined

import "testing"

func TestClassifyWindowsFileMetaReparseCases(t *testing.T) {
	const (
		tagSymlink    uint32 = 0xA000000C // IO_REPARSE_TAG_SYMLINK (name surrogate bit set)
		tagMountPoint uint32 = 0xA0000003 // IO_REPARSE_TAG_MOUNT_POINT / junction (name surrogate bit set)
		tagCloud1     uint32 = 0x9000101A // IO_REPARSE_TAG_CLOUD_1 (non-surrogate cloud placeholder)
		tagCloud6     uint32 = 0x9000601A // IO_REPARSE_TAG_CLOUD_6 (hydrated OneDrive cloud file)
	)

	cases := []struct {
		name        string
		attrs       uint32
		tag         uint32
		isDisk      bool
		wantRegular bool
		wantDir     bool
		wantSymlink bool
		wantOnline  bool
	}{
		{
			name:        "hydrated_onedrive_file",
			attrs:       WindowsAttrReparsePoint | 0x20, // REPARSE_POINT | ARCHIVE
			tag:         tagCloud6,
			isDisk:      true,
			wantRegular: true,
			wantDir:     false,
			wantSymlink: false,
			wantOnline:  false,
		},
		{
			name:        "offline_onedrive_placeholder_recall_on_data",
			attrs:       WindowsAttrReparsePoint | WindowsAttrRecallOnData,
			tag:         tagCloud1,
			isDisk:      true,
			wantRegular: true,
			wantDir:     false,
			wantSymlink: false,
			wantOnline:  true,
		},
		{
			name:        "offline_onedrive_placeholder_offline_attr",
			attrs:       WindowsAttrReparsePoint | WindowsAttrOffline,
			tag:         tagCloud1,
			isDisk:      true,
			wantRegular: true,
			wantDir:     false,
			wantSymlink: false,
			wantOnline:  true,
		},
		{
			name:        "hydrated_onedrive_directory",
			attrs:       WindowsAttrReparsePoint | WindowsAttrDirectory,
			tag:         tagCloud1,
			isDisk:      true,
			wantRegular: false,
			wantDir:     true,
			wantSymlink: false,
			wantOnline:  false,
		},
		{
			name:        "symlink_reparse_point_refused",
			attrs:       WindowsAttrReparsePoint,
			tag:         tagSymlink,
			isDisk:      true,
			wantRegular: false,
			wantDir:     false,
			wantSymlink: true,
			wantOnline:  false,
		},
		{
			name:        "junction_mount_point_refused",
			attrs:       WindowsAttrReparsePoint | WindowsAttrDirectory,
			tag:         tagMountPoint,
			isDisk:      true,
			wantRegular: false,
			wantDir:     false,
			wantSymlink: true,
			wantOnline:  false,
		},
		{
			name:        "unknown_reparse_tag_zero_fails_closed",
			attrs:       WindowsAttrReparsePoint | WindowsAttrRecallOnData,
			tag:         0,
			isDisk:      true,
			wantRegular: false,
			wantDir:     false,
			wantSymlink: true,
			wantOnline:  false,
		},
		{
			name:        "plain_regular_file",
			attrs:       0x20,
			tag:         0,
			isDisk:      true,
			wantRegular: true,
			wantDir:     false,
			wantSymlink: false,
			wantOnline:  false,
		},
		{
			name:        "non_disk_device_not_regular",
			attrs:       0x20,
			tag:         0,
			isDisk:      false,
			wantRegular: false,
			wantDir:     false,
			wantSymlink: false,
			wantOnline:  false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			gotReg, gotDir, gotSym, gotOnline := ClassifyWindowsFileMeta(tc.attrs, tc.tag, tc.isDisk)
			if gotReg != tc.wantRegular || gotDir != tc.wantDir || gotSym != tc.wantSymlink || gotOnline != tc.wantOnline {
				t.Fatalf("ClassifyWindowsFileMeta(attrs=0x%x, tag=0x%x, isDisk=%v) = (reg=%v, dir=%v, sym=%v, online=%v), want (reg=%v, dir=%v, sym=%v, online=%v)",
					tc.attrs, tc.tag, tc.isDisk,
					gotReg, gotDir, gotSym, gotOnline,
					tc.wantRegular, tc.wantDir, tc.wantSymlink, tc.wantOnline)
			}
		})
	}
}
