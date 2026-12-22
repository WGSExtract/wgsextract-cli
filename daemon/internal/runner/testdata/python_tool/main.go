//go:build windows

// A native test-tool entry point. Production process-tree ownership is reused so
// killing the launcher also kills Python and any descendants it started.
package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/winjob"
)

func run() int {
	executable, err := os.Executable()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	stem := strings.TrimSuffix(executable, filepath.Ext(executable))
	python, err := os.ReadFile(stem + ".python")
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	cmd := exec.Command(string(python), append([]string{stem + ".py"}, os.Args[1:]...)...)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	tree, err := winjob.StartProcessInTree(cmd, false)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	defer tree.Close()
	if err := cmd.Wait(); err != nil {
		if status, ok := err.(*exec.ExitError); ok {
			return status.ExitCode()
		}
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	return 0
}

func main() { os.Exit(run()) }
