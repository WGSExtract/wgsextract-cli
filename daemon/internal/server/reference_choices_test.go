package server

import "testing"

func TestReferenceResourceChoicesAcceptT2TOnlyForDbsnp(t *testing.T) {
	for _, action := range []string{"install", "verify", "remove"} {
		for _, tc := range []struct {
			resource, build string
			want            bool
		}{
			{"dbsnp", "hg38", true},
			{"dbsnp", "hg19", true},
			{"dbsnp", "t2t", true},
			{"dbsnp", "hg18", false},
			{"cytobands", "t2t", false},
			{"phylop", "t2t", false},
		} {
			if action != "install" && (tc.build != "t2t" || tc.resource == "phylop") {
				continue
			}
			got := validReferenceResourceChoices(tc.resource, action, map[string]any{"build": tc.build})
			if got != tc.want {
				t.Errorf("%s %s %s: got %v, want %v", action, tc.resource, tc.build, got, tc.want)
			}
		}
	}
}
