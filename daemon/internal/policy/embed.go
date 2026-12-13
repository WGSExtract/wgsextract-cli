package policy

import (
	"embed"
	"io/fs"
)

//go:embed embedded/defaults/*.json embedded/regions/*.json embedded/locales/*.json embedded/schemas/policy.1.schema.json
var embeddedPolicyFS embed.FS

//go:embed embedded/schemas/policy.1.schema.json
var embeddedPolicySchemaJSON []byte

// EmbeddedFS returns the read-only embedded canonical policy tree rooted at
// defaults/, regions/, locales/, and schemas/.
func EmbeddedFS() fs.FS {
	sub, err := fs.Sub(embeddedPolicyFS, "embedded")
	if err != nil {
		panic("embedded policy FS missing: " + err.Error())
	}
	return sub
}
