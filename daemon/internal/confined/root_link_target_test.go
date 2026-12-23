package confined

import (
	"encoding/binary"
	"testing"
	"unicode/utf16"
)

func hintReparseData(tag uint32, target string, relative bool) []byte {
	start := 16
	if tag == winReparseTagSymlink {
		start = 20
	}
	units := utf16.Encode([]rune(target))
	data := make([]byte, start+2*len(units))
	binary.LittleEndian.PutUint32(data, tag)
	binary.LittleEndian.PutUint16(data[4:], uint16(len(data)-8))
	binary.LittleEndian.PutUint16(data[10:], uint16(2*len(units)))
	if relative && start == 20 {
		binary.LittleEndian.PutUint32(data[16:], 1)
	}
	for i, u := range units {
		binary.LittleEndian.PutUint16(data[start+i*2:], u)
	}
	return data
}

func TestRootLinkHintStoredTargets(t *testing.T) {
	for _, tc := range []struct {
		name, target, want string
		tag                uint32
		relative           bool
	}{
		{"junction", `\??\C:\safe space-é\folder`, `C:\safe space-é\folder`, winReparseTagMountPoint, false},
		{"absolute symlink", `\??\D:\folder`, `D:\folder`, winReparseTagSymlink, false},
		{"UNC", `\??\UNC\server\share`, "", winReparseTagSymlink, false},
		{"volume GUID", `\??\Volume{00000000-0000-0000-0000-000000000001}\folder`, "", winReparseTagMountPoint, false},
		{"device path", `\\.\C:\folder`, "", winReparseTagSymlink, false},
		{"relative", `folder`, "", winReparseTagSymlink, true},
		{"relative flag", `C:\folder`, "", winReparseTagSymlink, true},
		{"cloud tag", `C:\folder`, "", winReparseTagCloudBase, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := reparseLinkHintTarget(hintReparseData(tc.tag, tc.target, tc.relative)); got != tc.want {
				t.Fatalf("target = %q, want %q", got, tc.want)
			}
		})
	}
}

func TestRootLinkHintRejectsMalformedReparseData(t *testing.T) {
	valid := hintReparseData(winReparseTagSymlink, `\??\C:\folder`, false)
	for i := 0; i < len(valid); i++ {
		if got := reparseLinkHintTarget(valid[:i]); got != "" {
			t.Fatalf("truncated at %d: %q", i, got)
		}
	}
	invalid := append([]byte(nil), valid...)
	binary.LittleEndian.PutUint16(invalid[8:], 1)
	if got := reparseLinkHintTarget(invalid); got != "" {
		t.Fatalf("unaligned target = %q", got)
	}
}
