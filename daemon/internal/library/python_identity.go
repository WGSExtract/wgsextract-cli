package library

import (
	"encoding/json"
	"math/big"
	"strconv"
)

// ParsePythonInode accepts st_ino as Python writes it: an unsigned integer of up
// to 128 bits. Two results are the same ID only if their digits are identical.
func ParsePythonInode(text string) (json.Number, bool) {
	if len(text) > 39 { // uint128 has at most 39 decimal digits.
		return "", false
	}
	value, ok := new(big.Int).SetString(text, 10)
	if !ok || value.Sign() < 0 || value.BitLen() > 128 || value.String() != text {
		return "", false
	}
	return json.Number(text), true
}

// PythonInode preserves the full unsigned Windows identifier at Python boundaries.
// Old stamps and POSIX stamps have no Ino128; a failed live Windows query is distinct.
func (s FileStamp) PythonInode() (json.Number, bool) {
	if s.Ino128Unavailable {
		return "", false
	}
	if s.Ino128 == "" {
		return json.Number(strconv.FormatUint(s.Ino, 10)), true
	}
	return ParsePythonInode(s.Ino128)
}

// PythonIdentityTuple is sent directly to the Python worker, never through a
// browser or float64. Older tokens keep the signed representation on volumes
// whose identity fits in 64 bits.
func (s FileStamp) PythonIdentityTuple() ([5]json.Number, bool) {
	inode, ok := s.PythonInode()
	if !ok {
		return [5]json.Number{}, false
	}

	identityNs := s.BirthTimeNs
	if identityNs == 0 {
		identityNs = s.CtimeNs
	}
	return [5]json.Number{json.Number(strconv.FormatUint(s.Dev, 10)), inode,
		json.Number(strconv.FormatInt(s.Size, 10)), json.Number(strconv.FormatInt(s.MtimeNs, 10)), json.Number(strconv.FormatInt(identityNs, 10))}, true
}

// versionIdentityTuple preserves the signed token bytes used before ReFS
// support when the file ID fits in 64 bits.
func (s FileStamp) versionIdentityTuple() ([5]json.Number, bool) {
	if s.Ino128 != "" || s.Ino128Unavailable {
		return s.PythonIdentityTuple()
	}
	var result [5]json.Number
	for i, value := range s.PythonTuple() {
		result[i] = json.Number(strconv.FormatInt(value, 10))
	}
	return result, true
}

// sameGeneration uses the same timestamp as the review token, but never
// substitutes a legacy file index for a missing or different full ID.
func (s FileStamp) sameGeneration(other FileStamp) bool {
	if !s.metaIdentity().SameObject(other.metaIdentity()) {
		return false
	}
	a, b := s.PythonTuple(), other.PythonTuple()
	return a[2] == b[2] && a[3] == b[3] && a[4] == b[4]
}

// A missing identity may still appear in a listing. It must not hash like a
// previous successful lookup, or authorize a destructive operation.
func (s FileStamp) reviewTuple() any {
	if s.Ino128 == "" && !s.Ino128Unavailable {
		return s.PythonTuple()
	}
	if tuple, ok := s.versionIdentityTuple(); ok {
		return tuple
	}
	return nil
}
