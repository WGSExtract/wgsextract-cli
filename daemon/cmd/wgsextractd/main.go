package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"syscall"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/hts"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/server"
)

func main() {
	if len(os.Args) > 1 {
		switch os.Args[1] {
		case "probe-dataless":
			os.Exit(runProbeDataless())
		case "sniff":
			os.Exit(runSniff(os.Args[2:]))
		}
	}
	if err := runServe(os.Args[1:]); err != nil {
		fmt.Fprintf(os.Stderr, "wgsextractd: %v\n", err)
		os.Exit(1)
	}
}

func runProbeDataless() int {
	res, err := dataless.Probe()
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(res)
	if err != nil {
		fmt.Fprintf(os.Stderr, "probe-dataless error: %v\n", err)
		return 1
	}
	return 0
}

func runSniff(paths []string) int {
	if len(paths) == 0 {
		fmt.Fprintln(os.Stderr, "usage: wgsextractd sniff <path> [path...]")
		return 2
	}
	type sniffOut struct {
		Path  string          `json:"path"`
		Info  *hts.HeaderInfo `json:"info,omitempty"`
		Error string          `json:"error,omitempty"`
	}
	results := make([]sniffOut, 0, len(paths))
	exitCode := 0
	for _, p := range paths {
		info, err := hts.SniffFile(p)
		if err != nil {
			results = append(results, sniffOut{Path: p, Error: err.Error()})
			exitCode = 1
			continue
		}
		results = append(results, sniffOut{Path: p, Info: info})
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(results)
	return exitCode
}

func runServe(args []string) error {
	fs := flag.NewFlagSet("wgsextractd", flag.ContinueOnError)
	host := fs.String("host", "127.0.0.1", "listen host")
	port := fs.Int("port", 0, "listen port (0 for OS-assigned)")
	nextDir := fs.String("next-dir", "", "directory containing built /next/ SPA assets")
	upstreamRaw := fs.String("upstream", "", "upstream Python job-server base URL for /v1/* proxy")
	remoteHash := fs.String("remote-password-hash", "", "scrypt password hash for remote access")
	pickerPortFlag := fs.Int("picker-port", 0, "Tauri native picker loopback port (overrides GFC_NATIVE_PICKER_PORT)")
	_ = fs.String("bundle", "", "bundle path (accepted for Tauri launch CLI compatibility)")
	_ = fs.String("ui", "", "UI override (accepted for Tauri launch CLI compatibility)")
	if err := fs.Parse(args); err != nil {
		return err
	}

	var upstreamURL *url.URL
	if *upstreamRaw != "" {
		u, err := url.Parse(*upstreamRaw)
		if err != nil {
			return fmt.Errorf("invalid --upstream URL: %w", err)
		}
		upstreamURL = u
	}

	pickerPort := *pickerPortFlag
	if pickerPort == 0 {
		if raw := os.Getenv("GFC_NATIVE_PICKER_PORT"); raw != "" {
			if parsed, err := strconv.Atoi(raw); err == nil && parsed > 0 {
				pickerPort = parsed
			}
		}
	}

	shutdownCh := make(chan struct{}, 1)
	triggerShutdown := func() {
		select {
		case shutdownCh <- struct{}{}:
		default:
		}
	}

	srv, err := server.New(server.Config{
		APIToken:           os.Getenv("GFC_API_TOKEN"),
		NextDistDir:        *nextDir,
		UpstreamURL:        upstreamURL,
		NativePickerPort:   pickerPort,
		RemotePasswordHash: *remoteHash,
		OnShutdown:         triggerShutdown,
	})
	if err != nil {
		return err
	}
	defer srv.Close()

	addr := net.JoinHostPort(*host, strconv.Itoa(*port))
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return fmt.Errorf("listen %s: %w", addr, err)
	}
	defer ln.Close()

	boundPort := ln.Addr().(*net.TCPAddr).Port
	srv.SetListenPort(boundPort)

	if portFile := os.Getenv("GFC_PORT_FILE"); portFile != "" {
		if err := writePortFileAtomic(portFile, boundPort); err != nil {
			return fmt.Errorf("write GFC_PORT_FILE: %w", err)
		}
	}

	httpSrv := &http.Server{
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}

	errCh := make(chan error, 1)
	go func() {
		if err := httpSrv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- err
		}
		close(errCh)
	}()

	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	defer signal.Stop(sigCh)

	select {
	case err := <-errCh:
		return err
	case <-sigCh:
	case <-shutdownCh:
	}

	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	return httpSrv.Shutdown(ctx)
}

func writePortFileAtomic(dest string, port int) error {
	dir := filepath.Dir(dest)
	tmp, err := os.CreateTemp(dir, ".wgsextractd-port-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	if _, err := fmt.Fprintf(tmp, "%d\n", port); err != nil {
		_ = tmp.Close()
		_ = os.Remove(tmpName)
		return err
	}
	if err := tmp.Close(); err != nil {
		_ = os.Remove(tmpName)
		return err
	}
	return os.Rename(tmpName, dest)
}
