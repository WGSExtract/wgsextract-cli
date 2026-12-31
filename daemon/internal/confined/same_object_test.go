package confined

import "testing"

func TestMayBeSameObjectRefusesOnUnknownIDs(t *testing.T) {
	serial := uint64(0x1122334455667788)
	refs := FileMeta{Dev: serial, Ino: 7, Ino128: "18446744073709551623"}
	other := FileMeta{Dev: serial, Ino: 7, Ino128: "36893488147419103239"}
	unknown := FileMeta{Dev: uint64(uint32(serial)), Ino: 7, Ino128Unavailable: true}
	ntfs := FileMeta{Dev: serial, Ino: 1<<63 | 7}
	for name, tc := range map[string]struct {
		a, b        FileMeta
		maybe, same bool
	}{
		"one ReFS object":                   {refs, refs, true, true},
		"ReFS objects sharing an index":     {refs, other, false, false},
		"same index, one ID unreadable":     {refs, unknown, true, false},
		"same index, both IDs unreadable":   {unknown, unknown, true, false},
		"other index, one ID unreadable":    {ntfs, unknown, false, false},
		"one NTFS object with a high index": {ntfs, ntfs, true, true},
	} {
		if got := tc.a.MayBeSameObject(tc.b); got != tc.maybe {
			t.Errorf("%s: MayBeSameObject = %v, want %v", name, got, tc.maybe)
		}
		if tc.a != tc.b {
			if got := tc.b.MayBeSameObject(tc.a); got != tc.maybe {
				t.Errorf("%s, reversed: MayBeSameObject = %v, want %v", name, got, tc.maybe)
			}
		}
		if got := tc.a.SameObject(tc.b); got != tc.same {
			t.Errorf("%s: SameObject = %v, want %v", name, got, tc.same)
		}
	}
}
