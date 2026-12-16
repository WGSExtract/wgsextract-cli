package netcost

import (
	"context"
	"errors"
	"io/fs"
	"os"
	"testing"
	"time"
)

type fakeDirInfo struct{ name string }

func (f fakeDirInfo) Name() string       { return f.name }
func (f fakeDirInfo) Size() int64        { return 0 }
func (f fakeDirInfo) Mode() fs.FileMode  { return fs.ModeDir | 0o755 }
func (f fakeDirInfo) ModTime() time.Time { return time.Time{} }
func (f fakeDirInfo) IsDir() bool        { return true }
func (f fakeDirInfo) Sys() any           { return nil }

func makeFakeEnv(
	nmOut string,
	nmErr error,
	files map[string]string,
	dirs map[string]bool,
	links map[string]string,
) LinuxEnv {
	return LinuxEnv{
		RunCommand: func(_ context.Context, _ string, _ ...string) (string, error) {
			if nmErr != nil {
				return "", nmErr
			}
			return nmOut, nil
		},
		ReadFile: func(path string) ([]byte, error) {
			if v, ok := files[path]; ok {
				return []byte(v), nil
			}
			return nil, os.ErrNotExist
		},
		Stat: func(path string) (os.FileInfo, error) {
			if dirs[path] {
				return fakeDirInfo{name: path}, nil
			}
			return nil, os.ErrNotExist
		},
		Readlink: func(path string) (string, error) {
			if v, ok := links[path]; ok {
				return v, nil
			}
			return "", os.ErrNotExist
		},
	}
}

func TestDetectLinuxWiredEthernetWithoutNM(t *testing.T) {
	t.Parallel()
	route := "" +
		"Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
		"enp2s0f1\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n" +
		"enp2s0f1\t0001A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0\n"
	env := makeFakeEnv(
		"",
		errors.New("exec: nmcli: executable file not found in $PATH"),
		map[string]string{
			"/proc/net/route":                   route,
			"/sys/class/net/enp2s0f1/type":      "1\n",
			"/sys/class/net/enp2s0f1/operstate": "up\n",
			"/sys/class/net/enp2s0f1/carrier":   "1\n",
			"/sys/class/net/enp2s0f1/uevent":    "INTERFACE=enp2s0f1\nIFINDEX=2\n",
		},
		map[string]bool{
			"/sys/class/net/enp2s0f1/device": true,
		},
		map[string]string{
			"/sys/class/net/enp2s0f1/device/driver": "../../../../bus/pci/drivers/r8169",
		},
	)
	if got := DetectLinux(context.Background(), env); got != Unconstrained {
		t.Fatalf("wired ethernet without NM = %q, want %q", got, Unconstrained)
	}
}

func TestDetectLinuxNetworkManagerMatchedToActivePhysicalUplink(t *testing.T) {
	t.Parallel()
	baseRoute := "" +
		"Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
		"enp2s0f1\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
	baseFiles := map[string]string{
		"/proc/net/route":                   baseRoute,
		"/sys/class/net/enp2s0f1/type":      "1\n",
		"/sys/class/net/enp2s0f1/operstate": "up\n",
		"/sys/class/net/enp2s0f1/carrier":   "1\n",
	}
	baseDirs := map[string]bool{
		"/sys/class/net/enp2s0f1/device": true,
	}

	t.Run("NM explicit yes on active ethernet overrides sysfs to constrained", func(t *testing.T) {
		t.Parallel()
		nmOut := "" +
			"GENERAL.DEVICE:enp2s0f1\nGENERAL.TYPE:ethernet\nGENERAL.STATE:100 (connected)\nGENERAL.METERED:yes\n\n" +
			"GENERAL.DEVICE:lo\nGENERAL.TYPE:loopback\nGENERAL.STATE:100 (connected (externally))\nGENERAL.METERED:unknown\n"
		env := makeFakeEnv(nmOut, nil, baseFiles, baseDirs, nil)
		if got := DetectLinux(context.Background(), env); got != Constrained {
			t.Fatalf("NM metered yes on active ethernet = %q, want %q", got, Constrained)
		}
	})

	t.Run("NM guessed yes on active wifi returns constrained", func(t *testing.T) {
		t.Parallel()
		route := "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
			"wlan0\t00000000\t0101A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0\n"
		nmOut := "GENERAL.DEVICE:wlan0\nGENERAL.TYPE:wifi\nGENERAL.STATE:100 (connected)\nGENERAL.METERED:yes (guessed)\n"
		env := makeFakeEnv(
			nmOut,
			nil,
			map[string]string{
				"/proc/net/route":                route,
				"/sys/class/net/wlan0/type":      "1\n",
				"/sys/class/net/wlan0/operstate": "up\n",
				"/sys/class/net/wlan0/carrier":   "1\n",
				"/sys/class/net/wlan0/uevent":    "DEVTYPE=wlan\n",
			},
			map[string]bool{
				"/sys/class/net/wlan0/device":   true,
				"/sys/class/net/wlan0/wireless": true,
			},
			nil,
		)
		if got := DetectLinux(context.Background(), env); got != Constrained {
			t.Fatalf("NM guessed yes on active wifi = %q, want %q", got, Constrained)
		}
	})

	t.Run("NM explicit no on active ethernet returns unconstrained", func(t *testing.T) {
		t.Parallel()
		nmOut := "GENERAL.DEVICE:enp2s0f1\nGENERAL.TYPE:ethernet\nGENERAL.STATE:100 (connected)\nGENERAL.METERED:no\n"
		env := makeFakeEnv(nmOut, nil, baseFiles, baseDirs, nil)
		if got := DetectLinux(context.Background(), env); got != Unconstrained {
			t.Fatalf("NM metered no on active ethernet = %q, want %q", got, Unconstrained)
		}
	})

	t.Run("connected bridge with NM no and no physical default route returns unknown", func(t *testing.T) {
		t.Parallel()
		route := "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
			"br0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
		nmOut := "GENERAL.DEVICE:br0\nGENERAL.TYPE:bridge\nGENERAL.STATE:100 (connected)\nGENERAL.METERED:no\n"
		env := makeFakeEnv(
			nmOut,
			nil,
			map[string]string{
				"/proc/net/route":              route,
				"/sys/class/net/br0/type":      "1\n",
				"/sys/class/net/br0/operstate": "up\n",
				"/sys/class/net/br0/carrier":   "1\n",
				"/sys/class/net/br0/uevent":    "DEVTYPE=bridge\nINTERFACE=br0\n",
			},
			map[string]bool{
				"/sys/class/net/br0/bridge": true,
			},
			nil,
		)
		if got := DetectLinux(context.Background(), env); got != Unknown {
			t.Fatalf("connected bridge with no physical default route = %q, want %q", got, Unknown)
		}
	})

	t.Run("metered backup beside unmetered primary does not force constrained", func(t *testing.T) {
		t.Parallel()
		route := "" +
			"Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
			"wwan0\t00000000\t0101010A\t0003\t0\t0\t700\t00000000\t0\t0\t0\n" +
			"enp2s0f1\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
		nmOut := "" +
			"GENERAL.DEVICE:enp2s0f1\nGENERAL.TYPE:ethernet\nGENERAL.STATE:100 (connected)\nGENERAL.METERED:no\n\n" +
			"GENERAL.DEVICE:wwan0\nGENERAL.TYPE:gsm\nGENERAL.STATE:100 (connected)\nGENERAL.METERED:yes\n"
		env := makeFakeEnv(
			nmOut,
			nil,
			map[string]string{
				"/proc/net/route":                   route,
				"/sys/class/net/enp2s0f1/type":      "1\n",
				"/sys/class/net/enp2s0f1/operstate": "up\n",
				"/sys/class/net/enp2s0f1/carrier":   "1\n",
				"/sys/class/net/wwan0/type":         "1\n",
				"/sys/class/net/wwan0/operstate":    "up\n",
				"/sys/class/net/wwan0/carrier":      "1\n",
				"/sys/class/net/wwan0/uevent":       "DEVTYPE=wwan\n",
			},
			map[string]bool{
				"/sys/class/net/enp2s0f1/device": true,
				"/sys/class/net/wwan0/device":    true,
			},
			nil,
		)
		if got := DetectLinux(context.Background(), env); got != Unconstrained {
			t.Fatalf("metered backup beside unmetered primary = %q, want %q", got, Unconstrained)
		}
	})
}

func TestDetectLinuxCellularAndUSBTether(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name   string
		iface  string
		uevent string
		driver string
	}{
		{
			name:   "wwan0 interface",
			iface:  "wwan0",
			uevent: "DEVTYPE=wwan\nINTERFACE=wwan0\n",
			driver: "../../../../bus/usb/drivers/qmi_wwan",
		},
		{
			name:   "rmnet cellular",
			iface:  "rmnet_data0",
			uevent: "INTERFACE=rmnet_data0\n",
		},
		{
			name:   "iphone usb tether ipheth",
			iface:  "enx001122334455",
			uevent: "INTERFACE=enx001122334455\n",
			driver: "../../../../bus/usb/drivers/ipheth",
		},
		{
			name:   "android usb tether rndis_host",
			iface:  "enx66778899aabb",
			uevent: "INTERFACE=enx66778899aabb\n",
			driver: "../../../../bus/usb/drivers/rndis_host",
		},
		{
			name:   "usb tether cdc_ncm",
			iface:  "enx112233445566",
			uevent: "INTERFACE=enx112233445566\n",
			driver: "../../../../bus/usb/drivers/cdc_ncm",
		},
		{
			name:   "usb0 without driver",
			iface:  "usb0",
			uevent: "INTERFACE=usb0\n",
		},
		{
			name:   "usb0 with unlisted driver stays constrained",
			iface:  "usb0",
			uevent: "INTERFACE=usb0\n",
			driver: "../../../../bus/usb/drivers/custom_usb_net",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			route := "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
				tc.iface + "\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
			links := map[string]string{}
			if tc.driver != "" {
				links["/sys/class/net/"+tc.iface+"/device/driver"] = tc.driver
			}
			env := makeFakeEnv(
				"",
				errors.New("nmcli unavailable"),
				map[string]string{
					"/proc/net/route":                           route,
					"/sys/class/net/" + tc.iface + "/type":      "1\n",
					"/sys/class/net/" + tc.iface + "/operstate": "up\n",
					"/sys/class/net/" + tc.iface + "/carrier":   "1\n",
					"/sys/class/net/" + tc.iface + "/uevent":    tc.uevent,
				},
				map[string]bool{
					"/sys/class/net/" + tc.iface + "/device": true,
				},
				links,
			)
			if got := DetectLinux(context.Background(), env); got != Constrained {
				t.Fatalf("DetectLinux(%s) = %q, want %q", tc.name, got, Constrained)
			}
		})
	}
}

func TestDetectLinuxBridgeNotMistakenForWiredEthernet(t *testing.T) {
	t.Parallel()
	t.Run("bridge alone returns unknown", func(t *testing.T) {
		t.Parallel()
		route := "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
			"br0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
		env := makeFakeEnv(
			"",
			errors.New("nmcli unavailable"),
			map[string]string{
				"/proc/net/route":              route,
				"/sys/class/net/br0/type":      "1\n",
				"/sys/class/net/br0/operstate": "up\n",
				"/sys/class/net/br0/carrier":   "1\n",
				"/sys/class/net/br0/uevent":    "INTERFACE=br0\n",
			},
			map[string]bool{
				"/sys/class/net/br0/bridge": true,
			},
			nil,
		)
		if got := DetectLinux(context.Background(), env); got != Unknown {
			t.Fatalf("software bridge br0 = %q, want %q", got, Unknown)
		}
	})

	t.Run("br0 metric 100 does not fall back to backup ethernet metric 700", func(t *testing.T) {
		t.Parallel()
		route := "" +
			"Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
			"eth0\t00000000\t0101A8C0\t0003\t0\t0\t700\t00000000\t0\t0\t0\n" +
			"br0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
		env := makeFakeEnv(
			"",
			errors.New("nmcli unavailable"),
			map[string]string{
				"/proc/net/route":               route,
				"/sys/class/net/br0/type":       "1\n",
				"/sys/class/net/br0/operstate":  "up\n",
				"/sys/class/net/br0/carrier":    "1\n",
				"/sys/class/net/br0/uevent":     "DEVTYPE=bridge\nINTERFACE=br0\n",
				"/sys/class/net/eth0/type":      "1\n",
				"/sys/class/net/eth0/operstate": "up\n",
				"/sys/class/net/eth0/carrier":   "1\n",
			},
			map[string]bool{
				"/sys/class/net/br0/bridge":  true,
				"/sys/class/net/eth0/device": true,
			},
			nil,
		)
		if got := DetectLinux(context.Background(), env); got != Unknown {
			t.Fatalf("br0(100) + backup eth0(700) = %q, want %q", got, Unknown)
		}
	})
}

func TestDetectLinuxTailscaleAlongsideWiredEthernet(t *testing.T) {
	t.Parallel()
	t.Run("tailscale present while ethernet holds default route", func(t *testing.T) {
		t.Parallel()
		route := "" +
			"Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
			"tailscale0\t00004064\t00000000\t0001\t0\t0\t0\t0000FFC0\t0\t0\t0\n" +
			"docker0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n" +
			"enp5s0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
		env := makeFakeEnv(
			"",
			errors.New("nmcli unavailable"),
			map[string]string{
				"/proc/net/route":                     route,
				"/sys/class/net/tailscale0/type":      "65534\n",
				"/sys/class/net/tailscale0/operstate": "unknown\n",
				"/sys/class/net/tailscale0/carrier":   "1\n",
				"/sys/class/net/enp5s0/type":          "1\n",
				"/sys/class/net/enp5s0/operstate":     "up\n",
				"/sys/class/net/enp5s0/carrier":       "1\n",
			},
			map[string]bool{
				"/sys/class/net/enp5s0/device": true,
			},
			map[string]string{"/sys/class/net/enp5s0/device/driver": "../../../../bus/pci/drivers/igc"},
		)
		if got := DetectLinux(context.Background(), env); got != Unconstrained {
			t.Fatalf("tailscale + ethernet = %q, want %q", got, Unconstrained)
		}
	})

	t.Run("tailscale exit node owns default route above wired ethernet", func(t *testing.T) {
		t.Parallel()
		route := "" +
			"Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
			"tailscale0\t00000000\t00000000\t0001\t0\t0\t0\t00000000\t0\t0\t0\n" +
			"enp5s0\t0001A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0\n"
		env := makeFakeEnv(
			"",
			errors.New("nmcli unavailable"),
			map[string]string{
				"/proc/net/route":                 route,
				"/sys/class/net/enp5s0/type":      "1\n",
				"/sys/class/net/enp5s0/operstate": "up\n",
				"/sys/class/net/enp5s0/carrier":   "1\n",
			},
			map[string]bool{
				"/sys/class/net/enp5s0/device": true,
			},
			map[string]string{"/sys/class/net/enp5s0/device/driver": "../../../../bus/pci/drivers/igc"},
		)
		if got := DetectLinux(context.Background(), env); got != Unconstrained {
			t.Fatalf("tailscale exit node over ethernet = %q, want %q", got, Unconstrained)
		}
	})
}

func TestDetectLinuxDualStackIndependentIPv4AndIPv6Selection(t *testing.T) {
	t.Parallel()
	t.Run("IPv4 ethernet metric 100 plus IPv6 cellular metric 600 returns constrained", func(t *testing.T) {
		t.Parallel()
		v4Route := "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
			"eth0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
		// metric 0x0258 == 600
		v6Route := "00000000000000000000000000000000 00 00000000000000000000000000000000 00 fe800000000000000000000000000001 00000258 00000001 00000000 00050003 wwan0\n"
		env := makeFakeEnv(
			"",
			errors.New("nmcli unavailable"),
			map[string]string{
				"/proc/net/route":                v4Route,
				"/proc/net/ipv6_route":           v6Route,
				"/sys/class/net/eth0/type":       "1\n",
				"/sys/class/net/eth0/operstate":  "up\n",
				"/sys/class/net/eth0/carrier":    "1\n",
				"/sys/class/net/wwan0/type":      "1\n",
				"/sys/class/net/wwan0/operstate": "up\n",
				"/sys/class/net/wwan0/carrier":   "1\n",
				"/sys/class/net/wwan0/uevent":    "DEVTYPE=wwan\n",
			},
			map[string]bool{
				"/sys/class/net/eth0/device":  true,
				"/sys/class/net/wwan0/device": true,
			},
			nil,
		)
		if got := DetectLinux(context.Background(), env); got != Constrained {
			t.Fatalf("IPv4 ethernet(100) + IPv6 wwan0(600) = %q, want %q", got, Constrained)
		}
	})

	t.Run("IPv4 ethernet plus active IPv6 unknown-type interface returns unknown", func(t *testing.T) {
		t.Parallel()
		v4Route := "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
			"eth0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
		v6Route := "00000000000000000000000000000000 00 00000000000000000000000000000000 00 fe800000000000000000000000000001 00000064 00000001 00000000 00050003 mystery0\n"
		env := makeFakeEnv(
			"",
			errors.New("nmcli unavailable"),
			map[string]string{
				"/proc/net/route":                   v4Route,
				"/proc/net/ipv6_route":              v6Route,
				"/sys/class/net/eth0/type":          "1\n",
				"/sys/class/net/eth0/operstate":     "up\n",
				"/sys/class/net/eth0/carrier":       "1\n",
				"/sys/class/net/mystery0/type":      "65534\n",
				"/sys/class/net/mystery0/operstate": "up\n",
				"/sys/class/net/mystery0/carrier":   "1\n",
			},
			map[string]bool{
				"/sys/class/net/eth0/device":     true,
				"/sys/class/net/mystery0/device": true,
			},
			nil,
		)
		if got := DetectLinux(context.Background(), env); got != Unknown {
			t.Fatalf("IPv4 ethernet + active IPv6 unknown-type = %q, want %q", got, Unknown)
		}
	})

	t.Run("equal-metric ethernet and unknown-type uplink returns unknown", func(t *testing.T) {
		t.Parallel()
		v4Route := "" +
			"Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
			"eth0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n" +
			"mystery0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
		env := makeFakeEnv(
			"",
			errors.New("nmcli unavailable"),
			map[string]string{
				"/proc/net/route":                   v4Route,
				"/sys/class/net/eth0/type":          "1\n",
				"/sys/class/net/eth0/operstate":     "up\n",
				"/sys/class/net/eth0/carrier":       "1\n",
				"/sys/class/net/mystery0/type":      "65534\n",
				"/sys/class/net/mystery0/operstate": "up\n",
				"/sys/class/net/mystery0/carrier":   "1\n",
			},
			map[string]bool{
				"/sys/class/net/eth0/device":     true,
				"/sys/class/net/mystery0/device": true,
			},
			nil,
		)
		if got := DetectLinux(context.Background(), env); got != Unknown {
			t.Fatalf("equal-metric eth0 + mystery0 = %q, want %q", got, Unknown)
		}
	})
}

func TestDetectLinuxWiFiAndIPv6AndNoRoute(t *testing.T) {
	t.Parallel()
	t.Run("wifi without NM metered signal", func(t *testing.T) {
		t.Parallel()
		route := "" +
			"Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
			"wlan0\t00000000\t0101A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0\n"
		env := makeFakeEnv(
			"",
			errors.New("nmcli unavailable"),
			map[string]string{
				"/proc/net/route":                route,
				"/sys/class/net/wlan0/type":      "1\n",
				"/sys/class/net/wlan0/operstate": "up\n",
				"/sys/class/net/wlan0/carrier":   "1\n",
				"/sys/class/net/wlan0/uevent":    "DEVTYPE=wlan\nINTERFACE=wlan0\n",
			},
			map[string]bool{
				"/sys/class/net/wlan0/device":   true,
				"/sys/class/net/wlan0/wireless": true,
			},
			map[string]string{"/sys/class/net/wlan0/device/driver": "../../../../bus/pci/drivers/iwlwifi"},
		)
		if got := DetectLinux(context.Background(), env); got != Unconstrained {
			t.Fatalf("wifi without NM = %q, want %q", got, Unconstrained)
		}
	})

	t.Run("ipv6 default route fallback on wired ethernet", func(t *testing.T) {
		t.Parallel()
		v6Route := "00000000000000000000000000000000 00 00000000000000000000000000000000 00 fe800000000000000000000000000001 00000064 00000001 00000000 00050003 eth0\n"
		env := makeFakeEnv(
			"",
			errors.New("nmcli unavailable"),
			map[string]string{
				"/proc/net/route":               "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n",
				"/proc/net/ipv6_route":          v6Route,
				"/sys/class/net/eth0/type":      "1\n",
				"/sys/class/net/eth0/operstate": "up\n",
				"/sys/class/net/eth0/carrier":   "1\n",
			},
			map[string]bool{
				"/sys/class/net/eth0/device": true,
			},
			nil,
		)
		if got := DetectLinux(context.Background(), env); got != Unconstrained {
			t.Fatalf("ipv6 ethernet = %q, want %q", got, Unconstrained)
		}
	})

	t.Run("no route returns unknown", func(t *testing.T) {
		t.Parallel()
		env := makeFakeEnv(
			"",
			errors.New("nmcli unavailable"),
			map[string]string{
				"/proc/net/route":      "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n",
				"/proc/net/ipv6_route": "",
			},
			nil,
			nil,
		)
		if got := DetectLinux(context.Background(), env); got != Unknown {
			t.Fatalf("no route = %q, want %q", got, Unknown)
		}
	})

	t.Run("down interface returns unknown", func(t *testing.T) {
		t.Parallel()
		route := "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
			"eth0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
		env := makeFakeEnv(
			"",
			errors.New("nmcli unavailable"),
			map[string]string{
				"/proc/net/route":               route,
				"/sys/class/net/eth0/type":      "1\n",
				"/sys/class/net/eth0/operstate": "down\n",
				"/sys/class/net/eth0/carrier":   "0\n",
			},
			map[string]bool{
				"/sys/class/net/eth0/device": true,
			},
			nil,
		)
		if got := DetectLinux(context.Background(), env); got != Unknown {
			t.Fatalf("down interface = %q, want %q", got, Unknown)
		}
	})

	t.Run("metric preference picks primary ethernet over backup cellular", func(t *testing.T) {
		t.Parallel()
		route := "" +
			"Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n" +
			"wwan0\t00000000\t0101010A\t0003\t0\t0\t700\t00000000\t0\t0\t0\n" +
			"eth0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
		env := makeFakeEnv(
			"",
			errors.New("nmcli unavailable"),
			map[string]string{
				"/proc/net/route":                route,
				"/sys/class/net/eth0/type":       "1\n",
				"/sys/class/net/eth0/operstate":  "up\n",
				"/sys/class/net/eth0/carrier":    "1\n",
				"/sys/class/net/wwan0/type":      "1\n",
				"/sys/class/net/wwan0/operstate": "up\n",
				"/sys/class/net/wwan0/carrier":   "1\n",
				"/sys/class/net/wwan0/uevent":    "DEVTYPE=wwan\n",
			},
			map[string]bool{
				"/sys/class/net/eth0/device":  true,
				"/sys/class/net/wwan0/device": true,
			},
			nil,
		)
		if got := DetectLinux(context.Background(), env); got != Unconstrained {
			t.Fatalf("primary ethernet + backup wwan0 = %q, want %q", got, Unconstrained)
		}
	})
}
