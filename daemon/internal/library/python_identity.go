package library

import (
	"encoding/json"
	"math/big"
	"strconv"
)

// pythonInode preserves the full unsigned Windows identifier at Python boundaries.
// Old stamps and POSIX stamps have no Ino128; a failed live Windows query is distinct.
func (s FileStamp) pythonInode() (json.Number, bool) {
	if s.Ino128Unavailable {
		return "", false
	}
	if s.Ino128 == "" {
		return json.Number(strconv.FormatUint(s.Ino, 10)), true
	}
	value, ok := new(big.Int).SetString(s.Ino128, 10)
	if !ok || value.Sign() < 0 || value.BitLen() > 128 || value.String() != s.Ino128 {
		return "", false
	}
	return json.Number(s.Ino128), true
}

// PythonIdentityTuple is sent directly to the Python worker, never through a
// browser or float64. Existing internal generation tokens keep PythonTuple.
func (s FileStamp) PythonIdentityTuple() ([5]json.Number, bool) {
	inode, ok := s.pythonInode()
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
