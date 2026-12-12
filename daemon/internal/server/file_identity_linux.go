//go:build linux

package server

import "syscall"

func statMtimeNs(st *syscall.Stat_t) int64 {
	return st.Mtim.Nano()
}

func statCtimeNs(st *syscall.Stat_t) int64 {
	return st.Ctim.Nano()
}
