// Package tpu reads what identifies a machine's Google Cloud TPU chips, for an environment's
// fingerprint and for the check of a pool against the machine: the slice's accelerator type, from
// the VM's metadata ("v6e-8"), how many chips the machine has, from the PCI processing
// accelerators of Google's vendor id in sysfs (not its NIC or disks), and how they appear: as /dev/accel<n> (TPU v4, v5e, v5p) or as the VFIO groups
// /dev/vfio/<n> (TPU v6e and later). Script prints what Parse reads, so the facts can be read
// through a shell on this machine or on an ssh host (Chips).
package tpu

import (
	"context"
	"fmt"
	"maps"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/uw-syfi/vibesys/cli/internal/clock"
	"github.com/uw-syfi/vibesys/cli/internal/core"
	"github.com/uw-syfi/vibesys/cli/internal/remote"
)

// The fingerprint facts this package reports. They are not the names another vendor's facts have.
const (
	// FactModel is the slice's accelerator type as the VM's metadata names it, such as v6e-8.
	FactModel = "tpu_accelerator_type"
	// FactChips is how many TPU chips the machine has: the unit of a pool.
	FactChips = "tpu_chip_count"
	// FactDevices is how the chips appear: DevicesAccel or DevicesVFIO.
	FactDevices = "tpu_devices"
)

// The ways chips appear, as FactDevices states them and [resources.tpu] devices names them.
const (
	DevicesAccel = "accel"
	DevicesVFIO  = "vfio"
)

// Timeout bounds the reading of the facts.
const Timeout = 2 * time.Minute

// Script is the POSIX shell script whose output Parse reads: the accelerator type the metadata
// server or the environment names, the PCI processing accelerators (class 0x12) of Google's vendor
// id (0x1ae0), which are the chips, and the accel devices and VFIO groups there are. A machine with no chip prints empty
// sections, which Parse refuses.
const Script = `echo '==type=='
t=${TPU_ACCELERATOR_TYPE:-}
if [ -z "$t" ] && command -v curl >/dev/null 2>&1; then
  t=$(curl -s -m 5 -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/accelerator-type 2>/dev/null)
fi
echo "$t"
echo '==pci=='
for d in /sys/bus/pci/devices/*; do
  [ "$(cat "$d/vendor" 2>/dev/null)" = 0x1ae0 ] || continue
  case $(cat "$d/class" 2>/dev/null) in 0x12*) echo "$d" ;; esac
done
echo '==accel=='
for d in /dev/accel[0-9]*; do [ -e "$d" ] && echo "$d"; done
echo '==vfio=='
for d in /dev/vfio/[0-9]*; do [ -e "$d" ] && echo "$d"; done
exit 0`

// Parse reads the facts from Script's output. The chips are Google's PCI processing accelerators.
// A machine with none is refused, and so is one whose chips are neither accel devices nor VFIO
// groups, one per chip and numbered 0 to n-1: a pool gives chip c as /dev/accel<c>, and the groups
// 0 to n-1 of a VFIO machine (whose numbers follow the IOMMU, not the chips: the check finds each
// chip's).
func Parse(out string) (map[string]string, error) {
	unavailable := func(format string, args ...any) error {
		return &core.Failure{Kind: core.FailureUnavailable, Message: "tpu: " + fmt.Sprintf(format, args...)}
	}
	s := sections(out)
	chips := len(s["pci"])
	if chips == 0 {
		return nil, unavailable("no PCI processing accelerator (class 0x12) of Google's vendor id (0x1ae0) is in /sys/bus/pci/devices")
	}
	devices := ""
	switch accel, vfio := numbered(s["accel"], "/dev/accel"), numbered(s["vfio"], "/dev/vfio/"); {
	case len(accel) > 0:
		if err := oneEach(accel, chips, "accel devices"); err != "" {
			return nil, unavailable("%s", err)
		}
		devices = DevicesAccel
	case len(vfio) > 0:
		if err := oneEach(vfio, chips, "VFIO groups"); err != "" {
			return nil, unavailable("%s", err)
		}
		devices = DevicesVFIO
	default:
		return nil, unavailable("the machine's %d TPU chips are neither /dev/accel* devices nor /dev/vfio/* groups", chips)
	}
	model := first(s["type"])
	if model == "" {
		model = "unknown"
	}
	return map[string]string{FactModel: model, FactChips: strconv.Itoa(chips), FactDevices: devices}, nil
}

// oneEach says what is wrong with device numbers that should be one per chip, numbered 0 to
// chips-1, or "".
func oneEach(numbers []int, chips int, what string) string {
	if len(numbers) != chips {
		return fmt.Sprintf("the machine has %d TPU chips and %d %s", chips, len(numbers), what)
	}
	slices.Sort(numbers)
	for i, n := range numbers {
		if n != i {
			return fmt.Sprintf("the %s are %v: they are not numbered 0 to %d, as a pool numbers the chips", what, numbers, chips-1)
		}
	}
	return ""
}

// numbered is the numbers of the device paths of the prefix, in order; a path whose rest is no
// number is not one of them.
func numbered(paths []string, prefix string) []int {
	var out []int
	for _, p := range paths {
		n, err := strconv.Atoi(strings.TrimPrefix(strings.TrimSpace(p), prefix))
		if err == nil && n >= 0 && strings.HasPrefix(strings.TrimSpace(p), prefix) {
			out = append(out, n)
		}
	}
	return out
}

// sections splits Script's output by its ==name== lines.
func sections(out string) map[string][]string {
	got := map[string][]string{}
	name := ""
	for _, line := range strings.Split(out, "\n") {
		trimmed := strings.TrimSpace(line)
		if strings.HasPrefix(trimmed, "==") && strings.HasSuffix(trimmed, "==") && len(trimmed) > 4 {
			name = strings.Trim(trimmed, "=")
			got[name] = got[name]
			continue
		}
		if name != "" && trimmed != "" {
			got[name] = append(got[name], line)
		}
	}
	return got
}

// first is the first line of a section, trimmed, or "".
func first(lines []string) string {
	if len(lines) == 0 {
		return ""
	}
	return strings.TrimSpace(lines[0])
}

// Chips reads the TPU facts of the machine the shell reaches, once for the fingerprint: they do
// not change while the program runs.
type Chips struct {
	Shell  remote.Shell
	Timers clock.Timers

	mu    sync.Mutex
	facts map[string]string
}

// GPUFacts returns the facts, reading them the first time.
func (c *Chips) GPUFacts(ctx context.Context) (map[string]string, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.facts != nil {
		return maps.Clone(c.facts), nil
	}
	facts, err := c.ProbeFacts(ctx)
	if err != nil {
		return nil, err
	}
	c.facts = facts
	return maps.Clone(facts), nil
}

// ProbeFacts reads a fresh observation without changing the fingerprint cache.
func (c *Chips) ProbeFacts(ctx context.Context) (map[string]string, error) {
	out, err := remote.Within(ctx, c.Timers, c.Shell, Timeout, []string{"sh", "-c", Script}, "")
	if err != nil {
		return nil, fmt.Errorf("reading the TPU chips: %w", err)
	}
	return Parse(out)
}
