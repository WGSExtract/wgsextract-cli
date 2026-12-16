//go:build linux

package netcost

import (
	"bytes"
	"context"
	"os"
	"os/exec"
)

func detectOS() string {
	return DetectLinux(context.Background(), LinuxEnv{
		RunCommand: runCommandC,
		ReadFile:   os.ReadFile,
		Stat:       os.Stat,
		Readlink:   os.Readlink,
	})
}

func runCommandC(ctx context.Context, name string, args ...string) (string, error) {
	cmd := exec.CommandContext(ctx, name, args...)
	cmd.Env = append(os.Environ(), "LC_ALL=C")
	var stdout bytes.Buffer
	cmd.Stdout = &stdout
	if err := cmd.Run(); err != nil {
		return "", err
	}
	return stdout.String(), nil
}
