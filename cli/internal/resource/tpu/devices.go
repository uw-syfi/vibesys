package tpu

import (
	"strconv"

	"github.com/uw-syfi/vibesys/cli/internal/core"
	"github.com/uw-syfi/vibesys/cli/internal/resource"
)

// The variables libtpu reads to run a process on part of a host's chips. A process given every chip
// of the host is told the same, of the host's whole shape.
const (
	// EnvVisibleChips names the chips the process may open, by number.
	EnvVisibleChips = "TPU_VISIBLE_CHIPS"
	// EnvChipsPerProcessBounds is the shape of the process's chips, x,y,z.
	EnvChipsPerProcessBounds = "TPU_CHIPS_PER_PROCESS_BOUNDS"
	// EnvProcessBounds is the shape of the processes of the slice: one, here.
	EnvProcessBounds = "TPU_PROCESS_BOUNDS"
	// EnvMeshControllerPort and EnvMeshControllerAddress are where the process's mesh controller
	// listens. Two processes of one host that listen on one port fail; each block has its own.
	EnvMeshControllerPort    = "TPU_MESH_CONTROLLER_PORT"
	EnvMeshControllerAddress = "TPU_MESH_CONTROLLER_ADDRESS"
)

// Shape is the variables the role sets that say a block's shape or its port, not its chips.
var Shape = []string{EnvChipsPerProcessBounds, EnvProcessBounds, EnvMeshControllerPort}

// basePort is the mesh controller port of the block that starts at chip 0, libtpu's default. A
// block that starts at chip c listens on basePort+c: blocks share no chip, so no port.
const basePort = 8476

// bounds is the shape of a block of chips of a host, by its size: a rectangle of the host's
// chips, as TPU hosts of 1, 4 and 8 chips (2x2 and 2x4) lay them out.
var bounds = map[int]string{1: "1,1,1", 2: "1,2,1", 4: "2,2,1", 8: "2,4,1"}

// Dev and Sysfs are where the chips' device nodes and PCI devices are, the check's first two
// arguments.
const (
	Dev   = "/dev"
	Sysfs = "/sys/bus/pci/devices"
)

// BusyScript is the check (TPUDevices.Check), run as /bin/sh -c BusyScript vibesys-tpu-check
// <dev> <sysfs> <devices> <chip>...: <devices> is "accel" or "vfio", and each chip's device under
// <dev> is opened, read and write, and closed at once. Chip c's device is accel<c>, or the VFIO
// group of the c-th of Google's PCI processing accelerators under <sysfs>, in the order of their
// addresses: the IOMMU numbers the groups in an order of its own. A chip libtpu holds cannot be opened again, so a chip that cannot be is held by a
// process the scheduler does not know of: the script prints the device, the processes it can see
// that hold it (pid and command, from /proc), and exits 1. A device the user may not open is named
// as that.
const BusyScript = `root=$1 sysfs=$2 devices=$3; shift 3
group_of() {
  i=0
  for d in "$sysfs"/*; do
    [ "$(cat "$d/vendor" 2>/dev/null)" = 0x1ae0 ] || continue
    case $(cat "$d/class" 2>/dev/null) in 0x12*) ;; *) continue ;; esac
    if [ "$i" = "$1" ]; then
      g=$(readlink "$d/iommu_group" 2>/dev/null) && echo "${g##*/}"
      return
    fi
    i=$((i + 1))
  done
}
for c in "$@"; do
  if [ "$devices" = vfio ]; then
    g=$(group_of "$c")
    if [ -z "$g" ]; then
      echo "tpu: chip $c is not among the TPU chips in $sysfs, or has no IOMMU group"
      exit 1
    fi
    dev=$root/vfio/$g
  else
    dev=$root/accel$c
  fi
  if [ ! -e "$dev" ]; then
    echo "tpu: $dev, the device of chip $c, is not on this machine"
    exit 1
  fi
  if [ ! -r "$dev" ] || [ ! -w "$dev" ]; then
    echo "tpu: $dev, the device of chip $c, is not open to this user ($(id -un 2>/dev/null))"
    exit 1
  fi
  # A subshell: a redirection that fails on a special built-in ends the shell that runs it.
  if ! (exec 3<>"$dev") 2>/dev/null; then
    who=
    for f in /proc/[0-9]*/fd/*; do
      if [ "$(readlink "$f" 2>/dev/null)" = "$dev" ]; then
        p=${f#/proc/}; p=${p%%/*}
        who="$who${who:+, }pid $p ($(cat /proc/$p/comm 2>/dev/null))"
      fi
    done
    [ -n "$who" ] || who="no process this check can see (it may run in another container or as another user)"
    echo "tpu: $dev is in use: chip $c is this job's, and another process holds it; held by $who"
    exit 1
  fi
done
exit 0`

// DevicesConfig configures NewDevices.
type DevicesConfig struct {
	// Machine names whose chips these are, as Config.Machine does.
	Machine string
	// Size is how many chips the pool has: every chip of the machine, 0 to Size-1. It is 1, 2, 4 or
	// 8, the chips of a TPU host.
	Size core.GPUCount
	// VFIO says the chips are VFIO groups, /dev/vfio/<n> (TPU v6e and later), not /dev/accel<n>.
	VFIO bool
}

// TPUDevices gives a job an aligned block of the machine's TPU chips. Create it with NewDevices.
//
// A container of a machine of accel devices is given the device nodes of its chips, and so cannot
// open another chip, with the libtpu variables that tell it which chips of the host they are. A
// container of a VFIO machine is given every group, since the IOMMU numbers them in an order that
// is not the chips', and the variables alone confine it, as they confine a host process: libtpu
// opens only the chips TPU_VISIBLE_CHIPS names.
type TPUDevices struct {
	id   core.PoolID
	size core.GPUCount
	vfio bool
}

var _ resource.Devices = (*TPUDevices)(nil)

// NewDevices returns the role, or a core.FailureInvalidInput naming what is wrong.
func NewDevices(cfg DevicesConfig) (*TPUDevices, error) {
	id, err := resource.PoolIDOf(core.ResourceTPU, cfg.Machine)
	switch {
	case err != nil:
		return nil, invalid("%v", err)
	case !cfg.Size.IsSet():
		return nil, invalid("the pool of %s has no size", cfg.Machine)
	case bounds[cfg.Size.Int()] == "":
		return nil, invalid("count = %d: a TPU host has 1, 2, 4 or 8 chips", cfg.Size.Int())
	}
	return &TPUDevices{id: id, size: cfg.Size, vfio: cfg.VFIO}, nil
}

// Kind implements resource.Devices.
func (*TPUDevices) Kind() core.ResourceKind { return core.ResourceTPU }

// Pool implements resource.Devices.
func (d *TPUDevices) Pool() (core.PoolID, core.GPUCount) { return d.id, d.size }

// Container implements resource.Devices: the block's chips, the variables that confine libtpu to
// them, and the check that no other process holds one.
func (d *TPUDevices) Container(g core.DeviceGroup) (resource.Attachment, error) {
	check, err := d.Check(g)
	if err != nil {
		return resource.Attachment{}, err
	}
	vars, err := d.Process(g)
	if err != nil {
		return resource.Attachment{}, err
	}
	nodes := resource.List(g)
	if d.vfio {
		nodes = resource.List(d.whole())
	}
	return resource.Attachment{
		GPUs:   resource.GPUs{TPU: nodes, TPUVFIO: d.vfio},
		GPUEnv: vars,
		Check:  check,
	}, nil
}

// Process implements resource.Devices: the libtpu variables of the block.
func (d *TPUDevices) Process(g core.DeviceGroup) (map[string]string, error) {
	if err := resource.CheckGroup(core.ResourceTPU, g, d.size); err != nil {
		return nil, invalid("%v", err)
	}
	chips := g.Devices()
	port := strconv.Itoa(basePort + int(chips[0]))
	return map[string]string{
		EnvVisibleChips:          resource.List(g),
		EnvChipsPerProcessBounds: bounds[len(chips)],
		EnvProcessBounds:         "1,1,1",
		EnvMeshControllerPort:    port,
		EnvMeshControllerAddress: "localhost:" + port,
	}, nil
}

// whole is every chip of the pool.
func (d *TPUDevices) whole() core.DeviceGroup {
	numbers := make([]uint32, d.size.Int())
	for i := range numbers {
		numbers[i] = uint32(i)
	}
	g, err := core.ParseDeviceGroup(numbers, d.size, "tpu")
	if err != nil {
		panic(err) // unreachable: the numbers are the pool's own
	}
	return g
}

// Check implements resource.Devices: BusyScript, over the block's chips.
func (d *TPUDevices) Check(g core.DeviceGroup) ([]string, error) {
	if err := resource.CheckGroup(core.ResourceTPU, g, d.size); err != nil {
		return nil, invalid("%v", err)
	}
	devices := "accel"
	if d.vfio {
		devices = "vfio"
	}
	argv := []string{"/bin/sh", "-c", BusyScript, "vibesys-tpu-check", Dev, Sysfs, devices}
	for _, c := range g.Devices() {
		argv = append(argv, strconv.Itoa(int(c)))
	}
	return argv, nil
}
