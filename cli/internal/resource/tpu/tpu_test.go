package tpu_test

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"

	"github.com/uw-syfi/vibesys/cli/internal/core"
	"github.com/uw-syfi/vibesys/cli/internal/resource"
	"github.com/uw-syfi/vibesys/cli/internal/resource/devicestest"
	"github.com/uw-syfi/vibesys/cli/internal/resource/resourcetest"
	"github.com/uw-syfi/vibesys/cli/internal/resource/tpu"
)

// facts is a Fake tpu.Facts: the facts it holds, until it is broken.
type facts struct {
	mu     sync.Mutex
	of     map[string]string
	broken bool
}

func (f *facts) GPUFacts(context.Context) (map[string]string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.broken {
		return nil, errors.New("the metadata server did not answer")
	}
	return maps.Clone(f.of), nil
}

func (f *facts) ProbeFacts(ctx context.Context) (map[string]string, error) { return f.GPUFacts(ctx) }

func (f *facts) brk() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.broken = true
}

// v6e8 is the facts of a v6e-8 host, as backend/tpu reads them.
func v6e8() *facts {
	return &facts{of: map[string]string{"tpu_accelerator_type": "v6e-8", "tpu_chip_count": "8", "tpu_devices": "vfio"}}
}

func count(t *testing.T, n int) core.GPUCount {
	t.Helper()
	c, err := core.ParseGPUCount(uint32(n), "test")
	if err != nil {
		t.Fatal(err)
	}
	return c
}

func group(t *testing.T, size core.GPUCount, devices ...uint32) core.DeviceGroup {
	t.Helper()
	g, err := core.ParseDeviceGroup(devices, size, "test")
	if err != nil {
		t.Fatal(err)
	}
	return g
}

func isInvalid(err error) bool {
	var f *core.Failure
	return errors.As(err, &f) && f.Kind == core.FailureInvalidInput
}

func TestTheTPUResourcePassesTheContract(t *testing.T) {
	resourcetest.Run(t, func(t *testing.T) resourcetest.Subject {
		f := v6e8()
		r, err := tpu.New(tpu.Config{Machine: "local", Facts: f})
		if err != nil {
			t.Fatal(err)
		}
		return resourcetest.Subject{Resource: r, Kind: core.ResourceTPU, Break: f.brk}
	})
}

// The resource claims nothing and attaches nothing of its own: a job's chips are its block's.
func TestTheResourceClaimsAndAttachesNothingItself(t *testing.T) {
	r, err := tpu.New(tpu.Config{Machine: "local", Facts: v6e8()})
	if err != nil {
		t.Fatal(err)
	}
	a, err := r.Attach(t.Context())
	if len(r.Claims()) != 0 || err != nil || !reflect.DeepEqual(a, resource.Attachment{}) {
		t.Errorf("Claims = %v, Attach = %+v, %v", r.Claims(), a, err)
	}
}

func TestOffersAreTheMachinesChips(t *testing.T) {
	r, err := tpu.New(tpu.Config{Machine: "local", Facts: v6e8()})
	if err != nil {
		t.Fatal(err)
	}
	offers, err := r.Offers(t.Context())
	if err != nil || len(offers) != 1 || offers[0].Vendor != core.VendorGoogle || offers[0].Model != core.ModelTPUv6e || offers[0].Count != 8 {
		t.Errorf("Offers = %+v, %v", offers, err)
	}
}

func TestASettingThatCannotBeIsRefused(t *testing.T) {
	for name, cfg := range map[string]tpu.Config{
		"no facts":           {Machine: "m"},
		"no machine":         {Facts: v6e8()},
		"a machine with a /": {Machine: "a/b", Facts: v6e8()},
	} {
		if _, err := tpu.New(cfg); !isInvalid(err) {
			t.Errorf("%s: %v, want an invalid-input failure", name, err)
		}
	}
	for _, n := range []int{3, 5, 6, 7, 12, 16, core.MaxPoolSize} {
		if _, err := tpu.NewDevices(tpu.DevicesConfig{Machine: "local", Size: count(t, n)}); !isInvalid(err) {
			t.Errorf("a pool of %d chips: %v, want an invalid-input failure", n, err)
		}
	}
}

func TestTPUDevicesPassTheContract(t *testing.T) {
	for _, size := range []int{1, 2, 4, 8} {
		for _, vfio := range []bool{false, true} {
			t.Run(fmt.Sprintf("%d chips, vfio %v", size, vfio), func(t *testing.T) {
				devicestest.Run(t, func(t *testing.T) devicestest.Subject {
					d, err := tpu.NewDevices(tpu.DevicesConfig{Machine: "local", Size: count(t, size), VFIO: vfio})
					if err != nil {
						t.Fatal(err)
					}
					return devicestest.Subject{Devices: d, Kind: core.ResourceTPU, Shape: tpu.Shape}
				})
			})
		}
	}
}

// A block is given the libtpu variables of its shape, its port its first chip's, and, on a VFIO
// machine, every group; a host process the variables alone.
func TestABlockIsGivenItsChipsAndItsShape(t *testing.T) {
	size := count(t, 8)
	d, err := tpu.NewDevices(tpu.DevicesConfig{Machine: "local", Size: size, VFIO: true})
	if err != nil {
		t.Fatal(err)
	}
	if id, n := d.Pool(); id != "tpu:local" || n != size {
		t.Errorf("Pool = %q, %d", id, n.Int())
	}
	for _, c := range []struct {
		chips  []uint32
		bounds string
		port   string
	}{
		{[]uint32{5}, "1,1,1", "8481"},
		{[]uint32{2, 3}, "1,2,1", "8478"},
		{[]uint32{4, 5, 6, 7}, "2,2,1", "8480"},
		{[]uint32{0, 1, 2, 3, 4, 5, 6, 7}, "2,4,1", "8476"},
	} {
		g := group(t, size, c.chips...)
		list := resource.List(g)
		vars := map[string]string{
			tpu.EnvVisibleChips: list, tpu.EnvChipsPerProcessBounds: c.bounds, tpu.EnvProcessBounds: "1,1,1",
			tpu.EnvMeshControllerPort: c.port, tpu.EnvMeshControllerAddress: "localhost:" + c.port,
		}
		check := append([]string{"/bin/sh", "-c", tpu.BusyScript, "vibesys-tpu-check", tpu.Dev, tpu.Sysfs, "vfio"}, strings.Split(list, ",")...)
		// Every VFIO group: the variables, not the devices, confine a VFIO machine's container.
		want := resource.Attachment{GPUs: resource.GPUs{TPU: "0,1,2,3,4,5,6,7", TPUVFIO: true}, GPUEnv: vars, Check: check}
		got, err := d.Container(g)
		if err != nil || !reflect.DeepEqual(got, want) {
			t.Errorf("Container(%v) = %+v, %v\nwant %+v", c.chips, got, err, want)
		}
		if p, err := d.Process(g); err != nil || !maps.Equal(p, vars) {
			t.Errorf("Process(%v) = %v, %v", c.chips, p, err)
		}
	}
}

// Every group the scheduler can give a pool is one the role takes, and every other is refused:
// TakeFor and CheckGroup agree on what a block is.
func TestTheSchedulerGivesOnlyBlocksTheRoleTakes(t *testing.T) {
	for _, n := range []int{1, 2, 4, 8} {
		size := count(t, n)
		d, err := tpu.NewDevices(tpu.DevicesConfig{Machine: "local", Size: size})
		if err != nil {
			t.Fatal(err)
		}
		id, _ := d.Pool()
		for want := 1; want <= n; want++ {
			g, ok := core.TakeFor(id, size, nil, count(t, want))
			if blocks := want&(want-1) == 0; ok != blocks {
				t.Errorf("a pool of %d: TakeFor(%d) = %v, %v; want ok %v", n, want, g.Devices(), ok, blocks)
			}
			if ok {
				if _, err := d.Container(g); err != nil {
					t.Errorf("a pool of %d: the role refuses the scheduler's %v: %v", n, g.Devices(), err)
				}
			}
		}
	}
}

// The check is a POSIX shell script: a shell reads it without a syntax error.
func TestTheCheckIsAShellScript(t *testing.T) {
	if out, err := exec.Command("sh", "-n", "-c", tpu.BusyScript).CombinedOutput(); err != nil {
		t.Fatalf("sh -n: %v: %s", err, out)
	}
}

// machine is a fake /dev and PCI sysfs of a host of n chips, laid out as accel devices or as VFIO
// groups. Its PCI devices include a NIC and a disk of Google's, which are no chips, and a VFIO
// machine's groups are numbered in an order that is not the chips', as on a v6e-8:
// the chip at the lowest address is group 3.
type machine struct{ dev, sysfs string }

func newMachine(t *testing.T, n int, vfio bool) machine {
	t.Helper()
	m := machine{dev: t.TempDir(), sysfs: t.TempDir()}
	groups := t.TempDir()
	write := func(path, text string) {
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	pci := func(addr, class string) string {
		d := filepath.Join(m.sysfs, addr)
		write(filepath.Join(d, "vendor"), "0x1ae0\n")
		write(filepath.Join(d, "class"), class+"\n")
		return d
	}
	pci("0000:00:0a.0", "0x020000") // the NIC
	pci("0000:00:0f.0", "0x010802") // the disk
	for c := range n {
		d := pci(fmt.Sprintf("0000:00:%02x.0", 0x10+c), "0x120000")
		if !vfio {
			write(m.path(c, ""), "")
			continue
		}
		g := fmt.Sprint((c + 3) % n)
		if err := os.Symlink(filepath.Join(groups, g), filepath.Join(d, "iommu_group")); err != nil {
			t.Fatal(err)
		}
		write(m.path(0, g), "")
	}
	return m
}

// path is the device of an accel chip, or of a VFIO group when group is set.
func (m machine) path(chip int, group string) string {
	if group != "" {
		return filepath.Join(m.dev, "vfio", group)
	}
	return filepath.Join(m.dev, fmt.Sprintf("accel%d", chip))
}

func (m machine) check(devices string, chips ...string) (string, error) {
	args := append([]string{"-c", tpu.BusyScript, "vibesys-tpu-check", m.dev, m.sysfs, devices}, chips...)
	out, err := exec.Command("/bin/sh", args...).CombinedOutput()
	return string(out), err
}

// exitCode is the status the check exited with, 0 when it passed.
func exitCode(err error) int {
	var exit *exec.ExitError
	if errors.As(err, &exit) {
		return exit.ExitCode()
	}
	return 0
}

// The check passes chips whose devices open, finding a VFIO chip's group from sysfs, and refuses
// with status 1, naming the device, a chip whose device is missing or cannot be opened: a directory
// stands for a device libtpu holds, which no open can take.
func TestTheCheckOpensEachChipsDevice(t *testing.T) {
	for _, vfio := range []bool{false, true} {
		devices, dev := "accel", func(m machine, c int) string { return m.path(c, "") }
		if vfio {
			devices, dev = "vfio", func(m machine, c int) string { return m.path(0, fmt.Sprint((c+3)%4)) }
		}
		m := newMachine(t, 4, vfio)
		if out, err := m.check(devices, "0", "1", "2", "3"); err != nil {
			t.Errorf("%s: every chip free: %v: %s", devices, err, out)
		}
		if out, err := m.check(devices, "4"); exitCode(err) != 1 || !strings.Contains(out, "4") {
			t.Errorf("%s: chip 4 is no chip, and the check said %q, %v", devices, out, err)
		}
		held := dev(m, 1)
		if err := os.Remove(held); err != nil {
			t.Fatal(err)
		}
		if err := os.Mkdir(held, 0o700); err != nil {
			t.Fatal(err)
		}
		if out, err := m.check(devices, "0", "1"); exitCode(err) != 1 || !strings.Contains(out, held+" is in use") {
			t.Errorf("%s: chip 1's device %s cannot be opened, and the check said %q, %v", devices, held, out, err)
		}
		if out, err := m.check(devices, "2", "3"); err != nil {
			t.Errorf("%s: chips 2 and 3 are free, and the check said %q, %v", devices, out, err)
		}
		if err := os.Remove(held); err != nil {
			t.Fatal(err)
		}
		if out, err := m.check(devices, "1"); exitCode(err) != 1 || !strings.Contains(out, held) {
			t.Errorf("%s: chip 1 has no device, and the check said %q, %v", devices, out, err)
		}
	}
}

// On a machine of accel devices a container is given only its own chips' devices.
func TestAnAccelBlockIsGivenOnlyItsChips(t *testing.T) {
	size := count(t, 4)
	d, err := tpu.NewDevices(tpu.DevicesConfig{Machine: "local", Size: size})
	if err != nil {
		t.Fatal(err)
	}
	for _, chips := range [][]uint32{{0}, {3}, {2, 3}, {0, 1, 2, 3}} {
		g := group(t, size, chips...)
		a, err := d.Container(g)
		if err != nil || a.GPUs != (resource.GPUs{TPU: resource.List(g)}) {
			t.Errorf("Container(%v).GPUs = %+v, %v", chips, a.GPUs, err)
		}
	}
}
