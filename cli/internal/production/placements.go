package production

import (
	"fmt"
	"maps"
	"path"
	"runtime"
	"runtime/debug"
	"slices"
	"strings"
	"time"

	cliv1 "github.com/uw-syfi/vibesys/cli/gen/vibesys/cli/v1"
	"github.com/uw-syfi/vibesys/cli/internal/app"
	"github.com/uw-syfi/vibesys/cli/internal/backend/amd"
	"github.com/uw-syfi/vibesys/cli/internal/backend/cpu"
	neuronfacts "github.com/uw-syfi/vibesys/cli/internal/backend/neuron"
	"github.com/uw-syfi/vibesys/cli/internal/backend/nvidia"
	tpufacts "github.com/uw-syfi/vibesys/cli/internal/backend/tpu"
	"github.com/uw-syfi/vibesys/cli/internal/clock"
	"github.com/uw-syfi/vibesys/cli/internal/core"
	"github.com/uw-syfi/vibesys/cli/internal/environment"
	"github.com/uw-syfi/vibesys/cli/internal/environment/apptainer"
	"github.com/uw-syfi/vibesys/cli/internal/environment/apptainer/clustercli"
	"github.com/uw-syfi/vibesys/cli/internal/environment/apptainer/localsif"
	"github.com/uw-syfi/vibesys/cli/internal/environment/docker"
	"github.com/uw-syfi/vibesys/cli/internal/environment/docker/dockercli"
	"github.com/uw-syfi/vibesys/cli/internal/environment/docker/machine"
	hostenv "github.com/uw-syfi/vibesys/cli/internal/environment/host"
	"github.com/uw-syfi/vibesys/cli/internal/environment/slurm"
	"github.com/uw-syfi/vibesys/cli/internal/gitwork"
	"github.com/uw-syfi/vibesys/cli/internal/lifecycle"
	"github.com/uw-syfi/vibesys/cli/internal/operator"
	"github.com/uw-syfi/vibesys/cli/internal/remote"
	"github.com/uw-syfi/vibesys/cli/internal/resource"
	"github.com/uw-syfi/vibesys/cli/internal/resource/gpu"
	"github.com/uw-syfi/vibesys/cli/internal/resource/kubernetes"
	"github.com/uw-syfi/vibesys/cli/internal/resource/mounts"
	"github.com/uw-syfi/vibesys/cli/internal/resource/neuron"
	"github.com/uw-syfi/vibesys/cli/internal/resource/tpu"
	"github.com/uw-syfi/vibesys/cli/internal/resource/rocm"
	"github.com/uw-syfi/vibesys/cli/internal/runtimedir"
	"github.com/uw-syfi/vibesys/cli/internal/task"
)

// machines are the environments this machine's jobs run in, and the placements a docker job can
// run on.
type machines struct {
	environments environment.Environments
	offers       []core.PlacementOffer
	// hostPool is the size of the pool host jobs take their GPUs from, unset when there is none.
	hostPool core.GPUCount
	// hostPoolKind is that pool's kind.
	hostPoolKind core.ResourceKind
	// claims are what the resources of each placement claim for a job that runs on it.
	claims map[string][]core.Claim
	probes map[string]app.Placement
	// clusters are what the apptainer placements ask their cluster, by placement: the daemon makes
	// their standing allocators and capacity readers from them.
	clusters map[string]clusterSide
}

// clusterSide is what an apptainer placement's cluster is asked through, beside its engine: the
// cluster, the scope its allocations are found by, and what each is sized for.
type clusterSide struct {
	Cluster   apptainer.Cluster
	Scope     string
	Sizing    apptainer.Sizing
	MaxTime   time.Duration
	Partition string
	// QueueTimeout is how long an allocation may wait in Slurm's queue: the placement's slurm
	// queue_timeout_seconds, as its engine bounds the wait for a container's allocation.
	QueueTimeout time.Duration
	// Clock is the time the placement's allocator reads.
	Clock clock.Clock
	// Survivors takes the boxes of standing allocations whose processes the placement's engine
	// did not confirm killed (apptainer.Engine.TakeSurvivors).
	Survivors func() []apptainer.Survivor
}

// processesLeft takes, of every apptainer placement's engine, the standing allocations where
// processes of a container were not confirmed killed: supervisor.Config.ProcessesLeft.
func (m machines) processesLeft() []lifecycle.ProcessesLeft {
	var out []lifecycle.ProcessesLeft
	for _, name := range slices.Sorted(maps.Keys(m.clusters)) {
		for _, s := range m.clusters[name].Survivors() {
			out = append(out, lifecycle.ProcessesLeft{Allocation: s.Job, Detail: s.Err.Error()})
		}
	}
	return out
}

// machineEnvironments are the environments this machine has: the host, and docker on each
// placement of the operator config, whose engine runs on this machine, on another one over ssh,
// or on another one inside Slurm allocations, with the resources the placement gives. The daemon
// fingerprints them and the supervisors run jobs in them, so both see the same.
//
// Making them does not touch Docker or another machine: a machine without it fails a docker job
// with a message that says so, and host jobs are unaffected. A config that cannot be read stops
// the daemon, since a job run without what the operator asked for would mislead.
//
// What one daemon stages and builds is one scope per placement, named by its runtime directory. On
// this machine the containers of one run are a scope of their own, named by containerKey, the run's
// directory, because the daemon may run several jobs at once there: a run sweeps away the
// containers of its scope it does not own, which are what an earlier attempt of the same job left.
// An apptainer placement may run several jobs at once too, each in an allocation of its own, so
// each run is a scope of its own there as well, under the placement's: its staged directories and
// its allocations are named by both, and runs (in the runtime directory) says which runs live, so
// that a run clears what a dead job of the placement left and never what a live one uses. Another
// machine runs one job of the daemon at a time (operator.Parse refuses more), so there the
// containers and the Slurm allocations stay in the placement's scope, which a run sweeps whole.
func (p Process) machineEnvironments(op *cliv1.OperatorConfig, clk Clocks, dir runtimedir.Dir, containerKey string) (machines, error) {
	local := cpu.New(cpu.Host(), clk)
	// One per process, shared by its placements' engines and machines: a second one would wait on
	// the lock the first holds for the same run.
	runs := runtimedir.NewRuns(dir.PlacementRuns())
	// One lock of the builds of each tag per Docker the placements build with, so that jobs of two
	// placements that need one image build it once (engineBuilds).
	builds := engineBuilds{}
	providers := map[string]*docker.Provider{}
	out := machines{claims: map[string][]core.Claim{}, probes: map[string]app.Placement{}, clusters: map[string]clusterSide{}}
	names := slices.Sorted(maps.Keys(op.GetPlacements()))
	// Zero is the default grace: the environments take it from environment.DefaultGrace.
	grace := seconds(op.GetStopGraceSeconds(), 0)
	pools, err := poolsOf(op)
	if err != nil {
		return machines{}, fmt.Errorf("the operator config %s: %w", operator.Path(p.Getenv, p.Home), err)
	}
	hostPool, err := hostPoolOf(pools)
	if err != nil {
		return machines{}, err
	}
	for _, name := range names {
		provider, side, err := p.placement(clk, dir, containerKey, runs, builds, local, name, op.GetPlacements()[name], grace, pools[name])
		if err != nil {
			return machines{}, fmt.Errorf("the operator config %s, placements.%s: %w", operator.Path(p.Getenv, p.Home), name, err)
		}
		providers[name] = provider
		if side != nil {
			out.clusters[name] = *side
		}
		probe, err := placementProbe(name, op.GetPlacements()[name], provider)
		if err != nil {
			return machines{}, fmt.Errorf("the operator config %s, placements.%s: %w", operator.Path(p.Getenv, p.Home), name, err)
		}
		out.probes[name] = probe
		offer := provider.Offer()
		declared, err := operator.PoolOf(name, op.GetPlacements()[name])
		if err != nil {
			return machines{}, fmt.Errorf("the operator config %s: %w", operator.Path(p.Getenv, p.Home), err)
		}
		offer.Pool = declared.Size
		out.offers = append(out.offers, offer)
		out.claims[name] = provider.Claims()
	}
	var hostDevices resource.Devices
	if hostPool != nil {
		hostDevices = hostPool.devices
		out.hostPool, out.hostPoolKind = hostPool.pool.Size, hostPool.kind
	}
	out.environments = environment.Kinds{
		// A host job is given the GPUs of the machine's pool as variables, which nothing enforces.
		core.EnvironmentHost: func(t environment.Target) (environment.Environment, error) {
			return hostenv.New(hostenv.Config{Backend: local, Timers: clk, Grace: grace, Devices: hostDevices, GPUs: t.GPUs}), nil
		},
		core.EnvironmentDocker: func(t environment.Target) (environment.Environment, error) {
			provider, ok := providers[t.Placement]
			if !ok {
				return nil, &core.Failure{Kind: core.FailureInvalidInput, Message: fmt.Sprintf(
					"placement %q is not in the operator config (its placements: %s)", t.Placement, strings.Join(names, ", "))}
			}
			return provider.Environment(t)
		},
	}
	return out, nil
}

// probe is the program a local placement's containers probe a candidate's server with: this
// binary, when it is a static build for Linux, as a release is, since the containers run it
// whatever libraries their image has. Any other build has none, and its placements run no task
// of two images.
func (p Process) probe() string {
	if p.Outside.Probe != "" {
		return p.Outside.Probe
	}
	if runtime.GOOS != "linux" || !path.IsAbs(p.Executable) || !static() {
		return ""
	}
	return p.Executable
}

// static reports whether this binary was built without cgo, so that it links no C library.
func static() bool {
	info, ok := debug.ReadBuildInfo()
	if !ok {
		return false
	}
	for _, s := range info.Settings {
		if s.Key == "CGO_ENABLED" {
			return s.Value == "0"
		}
	}
	return false
}

// TaskSchemas names the task schema versions this build reads, as --version prints them.
func TaskSchemas() string { return task.SchemasText() }

// CurrentVersions are the revisions of the contract this build speaks, as `--version --json` prints
// them beside the build's identity, so a program that would use this tool learns whether it can
// without starting a daemon.
func CurrentVersions() core.Versions { return core.CurrentVersions() }

// scopeOf is the scope of a placement's work, keyed by a directory: the daemon's runtime directory,
// or a run's. The placement "default" keeps the scope the daemon's one placement of an earlier build
// had, so a daemon of this build sweeps what one before it left; another placement has one
// of its own, so that two placements on one engine never sweep each other's containers.
func scopeOf(key, name string) string {
	if name == operator.DefaultPlacement {
		return docker.ScopeFor(key)
	}
	return docker.ScopeFor(key + "\x00placement\x00" + name)
}

// engineBuilds are the locks of the builds of each tag, by the Docker a placement builds with: this
// machine's ("" names it) for a local placement and for every apptainer placement, whose images
// this machine's Docker builds, and the remote host's for a remote placement.
type engineBuilds map[string]*docker.Builds

// of returns the lock of the builds on the Docker of the host, made on first use.
func (e engineBuilds) of(host string) *docker.Builds {
	b, ok := e[host]
	if !ok {
		b = docker.NewBuilds()
		e[host] = b
	}
	return b
}

// placement makes the docker environments of one placement.
func (p Process) placement(clk Clocks, dir runtimedir.Dir, containerKey string, runs docker.Runs, builds engineBuilds, local *cpu.Backend, name string, pl *cliv1.Placement, grace time.Duration, pool *pooled) (*docker.Provider, *clusterSide, error) {
	scope := scopeOf(dir.Path(), name)
	var source docker.Source = docker.TaskSource{Tasks: gitwork.Tasks{}}
	if p.Outside.Source != nil {
		source = p.Outside.Source
	}
	var files task.Files = gitwork.Tasks{}
	if p.Outside.Files != nil {
		files = p.Outside.Files
	}
	cfg := docker.Config{
		Source: source, Timers: clk, Clock: clk, IDs: dockercli.RandomIDs{}, Scope: scope,
		User: docker.User{UID: p.UID, GID: p.GID}, Placement: name, Grace: grace,
		Candidates: docker.CandidateFiles{Files: files},
	}
	engineCfg := dockercli.Config{Timers: clk}
	var shell remote.Shell = remote.Local{}
	where := "local"
	if pl.GetKind() == cliv1.PlacementKind_PLACEMENT_KIND_LOCAL {
		cfg.Scope = scopeOf(containerKey, name)
		cfg.Backend = local
		cfg.Machine = machine.Local{CacheRoot: p.cacheRoot(), As: cfg.User}
		cfg.Probe = p.probe()
		cfg.Builds = builds.of("")
	} else {
		r := pl.GetRemote()
		ssh := remote.SSH{Host: r.GetHost(), Program: orDefault(r.GetSshCommand(), "ssh")}
		shell, where, engineCfg.Shell = ssh, r.GetHost(), ssh
		cfg.Backend = cpu.New(&remote.CPU{Shell: ssh, Timers: clk, Timeout: machine.CallTimeout}, clk)
		staging := &machine.Remote{
			Shell: ssh, Rsync: remote.Rsync{SSH: ssh, Program: orDefault(r.GetRsyncCommand(), "rsync"), Timers: clk},
			Root: r.GetRemoteWorkspaceRoot(), Scope: scope, Timers: clk,
		}
		cfg.Builds = builds.of(r.GetHost())
		if pl.GetKind() == cliv1.PlacementKind_PLACEMENT_KIND_APPTAINER {
			// Each job's runs are a scope of their own, under the placement's.
			cfg.Scope = scopeOf(containerKey, name)
			staging.Run, staging.Runs = cfg.Scope, runs
			// Its images are built by this machine's Docker.
			cfg.Builds = builds.of("")
		}
		cfg.Machine = staging
		if p.Outside.Machine != nil {
			cfg.Machine = p.Outside.Machine
		}
	}
	s := pl.GetSlurm()
	if s != nil {
		gpus, err := operator.PoolOf(name, pl)
		if err != nil {
			return nil, nil, err
		}
		engineCfg.Allocator = slurm.Allocator{
			Partition: s.GetPartition(), GPUs: gpus.Size.Int(), GresType: gpus.GresType, CPUs: int(s.GetCpus()),
			Memory: s.GetMemory(), Arguments: s.GetSrunArguments(), Builder: slurm.BuilderName(scope),
		}
		engineCfg.StartTimeout = seconds(s.GetQueueTimeoutSeconds(), slurm.DefaultQueueTimeout)
	}
	if pl.GetKind() == cliv1.PlacementKind_PLACEMENT_KIND_APPTAINER {
		return p.apptainerPlacement(clk, cfg, scope, runs, pl)
	}
	engine, err := dockercli.New(engineCfg)
	if err != nil {
		return nil, nil, err
	}
	cfg.Engine = engine
	if s != nil {
		cfg.Engine = slurm.Engine{
			Inner: engine, Scheduler: slurm.CLI{Shell: engineCfg.Shell, Timers: clk, Poll: seconds(s.GetPollIntervalSeconds(), slurm.DefaultPollInterval)},
			Builders: slurm.Buildx{Shell: engineCfg.Shell, Timers: clk, Name: slurm.BuilderName(scope)},
		}
	}
	var counted core.GPUCount
	if pool != nil {
		counted, cfg.Devices = pool.pool.Size, pool.devices
	}
	if cfg.Resources, err = resources(pl.GetResources(), shell, where, where, clk, &amd.GPUs{Shell: shell, Timers: clk}, counted); err != nil {
		return nil, nil, err
	}
	provider, err := docker.New(cfg)
	return provider, nil, err
}

// isolated says whether the placement keeps a measure apart from its other jobs by itself
// (schedule.Offered.Isolated): an apptainer placement runs each job in allocations of its own, and
// a measured container's holds its whole node, a reused one included (apptainer.Engine sizes every
// reusable allocation for a measured container, and a claim of one is its alone). An ssh or slurm
// placement runs its jobs' containers in one Docker daemon outside Slurm's cgroups, and a local one
// on this machine, so a measure holds those whole.
func isolated(pl *cliv1.Placement) bool {
	return pl.GetKind() == cliv1.PlacementKind_PLACEMENT_KIND_APPTAINER
}

// gpuScript names the node script whose output the rocm resource of an apptainer placement reads.
const gpuScript = "gpu"

// apptainerPlacement makes the docker environments of a placement of the apptainer kind: this
// machine's Docker builds and exports the images, the login node stages the runs' directories on
// the file system the nodes share, and the cluster runs the containers in its allocations. The
// machine and the GPUs are what the nodes say inside the allocations, never the login node.
//
// cfg.Scope is the run's, and scope the placement's, under which runs says which runs live.
func (p Process) apptainerPlacement(clk Clocks, cfg docker.Config, scope string, runs docker.Runs, pl *cliv1.Placement) (*docker.Provider, *clusterSide, error) {
	var local interface {
		docker.Engine
		apptainer.Exporter
	}
	local, err := p.localDocker(clk)
	if err != nil {
		return nil, nil, err
	}
	s, a := pl.GetSlurm(), pl.GetApptainer()
	runtime := apptainer.RuntimeApptainer
	var converter apptainer.Converter
	var localDir string
	if a.GetRuntime() == cliv1.ContainerRuntime_CONTAINER_RUNTIME_PYXIS {
		// The login node makes each image's squashfs from its files, streamed from here.
		runtime = apptainer.RuntimePyxis
	} else if p.Outside.Converter != nil {
		converter, localDir = p.Outside.Converter, p.localScratch(a)
	} else {
		// The images are converted to SIFs here, where Docker built them; the cluster only runs them.
		sif, err := localsif.New(p.Getenv("PATH"), clk, cfg.Grace)
		if err != nil {
			return nil, nil, err
		}
		converter, localDir = sif, p.localScratch(a)
	}
	ssh := remote.SSH{Host: pl.GetRemote().GetHost(), Program: orDefault(pl.GetRemote().GetSshCommand(), "ssh")}
	var cluster apptainer.Cluster
	if p.Outside.Cluster != nil {
		cluster = p.Outside.Cluster(ssh.Host)
	} else {
		cluster, err = clustercli.New(clustercli.Config{
			Shell: ssh, Timers: clk, Submit: orDefault(a.GetSubmitCommand(), "sbatch"), Program: a.GetProgram(),
			Runtime: runtime, Poll: seconds(s.GetPollIntervalSeconds(), clustercli.DefaultPoll),
		})
		if err != nil {
			return nil, nil, err
		}
	}
	var scripts map[string]string
	if pl.GetResources().GetRocm() != nil {
		scripts = map[string]string{gpuScript: amd.Script}
	}
	gpus, err := operator.PoolOf(cfg.Placement, pl)
	if err != nil {
		return nil, nil, err
	}
	sizing := apptainer.Sizing{
		Partition: s.GetPartition(), GPUs: gpus.Size.Int(), GresType: gpus.GresType,
		CPUs: int(s.GetCpus()), Memory: s.GetMemory(), Arguments: a.GetSubmitArguments(),
	}
	eng, err := apptainer.New(apptainer.Config{
		Local: local, Export: local, Cluster: cluster, Root: pl.GetRemote().GetRemoteWorkspaceRoot(), Scope: scope, Runs: runs,
		Timers: clk, Clock: clk, Poll: seconds(s.GetPollIntervalSeconds(), apptainer.DefaultPoll),
		QueueTimeout: seconds(s.GetQueueTimeoutSeconds(), apptainer.DefaultQueueTimeout),
		Sizing:       sizing,
		NodeScripts:  scripts, Runtime: runtime, Converter: converter, LocalDir: localDir,
		Idle: seconds(a.GetIdleReleaseSeconds(), 0), AllocationLimit: seconds(a.GetAllocationLimitSeconds(), 0),
		MaxTime:        seconds(s.GetMaxTimeSeconds(), 0),
		ConvertTimeout: seconds(a.GetConvertTimeoutSeconds(), apptainer.DefaultConvertTimeout),
	})
	if err != nil {
		return nil, nil, err
	}
	cfg.Engine, cfg.Backend, cfg.Probe = eng, eng.Backend(), p.probe()
	// A job started in a standing allocation names it by this label, and its container runs inside it.
	cfg.AllocationLabel = apptainer.LabelAllocation
	unread := map[string]string{amd.FactModel: apptainer.Unread, amd.FactCount: apptainer.Unread, amd.FactDriver: apptainer.Unread}
	facts := apptainer.Facts{Engine: eng, Script: gpuScript, Parse: amd.Parse, Unread: unread}
	// The GPUs a job gets are its own allocation's: Slurm keeps two allocations off one GPU, and
	// gives a measure of [slurm] exclusive the whole node. So they are claimed per placement, named
	// by the placement and the cluster's login node: a measure holds its own placement's GPUs alone,
	// and the jobs of the cluster's other placements run beside it, in allocations of their own.
	if gpus.Size.IsSet() && gpus.GresType == "" && gpus.Vendor == core.VendorAMD {
		// No GPU resource to ask the cluster for: each job's allocation is a whole node (Sizing),
		// and the environment hands the job the devices it asked for of it, by variable.
		machine := cfg.Placement + "@" + ssh.Host
		devices, err := rocm.NewDevices(rocm.DevicesConfig{Machine: machine, Size: gpus.Size})
		if err != nil {
			return nil, nil, fmt.Errorf("%s: %w", gpus.Key, err)
		}
		cfg.Devices, cfg.AssignDevices = devices, true
	}
	// The GPUs of a cluster's placement are no pool the daemon counts: its resource claims them as
	// one whole, and gives the container the check, and the driver's devices a job's group names.
	if cfg.Resources, err = resources(pl.GetResources(), ssh, ssh.Host, cfg.Placement+"@"+ssh.Host, clk, facts, core.GPUCount{}); err != nil {
		return nil, nil, err
	}
	provider, err := docker.New(cfg)
	if err != nil {
		return nil, nil, err
	}
	return provider, &clusterSide{
		Cluster: cluster, Scope: scope, Sizing: sizing, MaxTime: seconds(s.GetMaxTimeSeconds(), 0), Partition: s.GetPartition(),
		QueueTimeout: seconds(s.GetQueueTimeoutSeconds(), apptainer.DefaultQueueTimeout), Clock: clk,
		Survivors: eng.TakeSurvivors,
	}, nil
}

// localDocker is this machine's Docker, which builds and exports the images of an apptainer
// placement.
func (p Process) localDocker(clk Clocks) (interface {
	docker.Engine
	apptainer.Exporter
}, error) {
	if p.Outside.Docker != nil {
		return p.Outside.Docker, nil
	}
	return dockercli.New(dockercli.Config{Timers: clk})
}

// resources are the resources of a placement, each made by its own package from its section. where
// names the machine the placement reaches, and gpus whose GPUs a job of it gets, which names their
// claim. The AMD GPUs' facts are read by amdFacts. A pool is the number of GPUs the daemon hands out
// by number, zero for GPUs every job gets whole.
func resources(r *cliv1.Resources, shell remote.Shell, where, gpus string, clk Clocks, amdFacts rocm.Facts, pool core.GPUCount) ([]resource.Resource, error) {
	var out []resource.Resource
	if r.GetRocm() != nil {
		res, err := rocm.New(rocm.Config{Machine: gpus, Facts: amdFacts, Pool: pool})
		if err != nil {
			return nil, err
		}
		out = append(out, res)
	}
	if r.GetNeuron() != nil {
		// Always a pool: each job is given its range of NeuronCores (NeuronDevices).
		res, err := neuron.New(neuron.Config{Machine: gpus, Facts: &neuronfacts.Devices{Shell: shell, Timers: clk}})
		if err != nil {
			return nil, err
		}
		out = append(out, res)
	}
	if r.GetTpu() != nil {
		// Always a pool: each job is given its block of chips (TPUDevices).
		res, err := tpu.New(tpu.Config{Machine: gpus, Facts: &tpufacts.Chips{Shell: shell, Timers: clk}})
		if err != nil {
			return nil, err
		}
		out = append(out, res)
	}
	if g := r.GetGpu(); g != nil {
		cfg := gpu.Config{Devices: "all", Runtime: g.GetRuntime(), Machine: gpus, Facts: &nvidia.GPUs{Shell: shell, Timers: clk}}
		if pool.IsSet() {
			// Each job is given the devices of its group (NVIDIADevices), by number.
			cfg.Devices, cfg.Pool = "", pool
		}
		res, err := gpu.New(cfg)
		if err != nil {
			return nil, err
		}
		out = append(out, res)
	}
	if k := r.GetKubernetes(); k != nil {
		res, err := kubernetes.New(kubernetes.Config{
			Kubeconfig: k.GetKubeconfig(), Registry: k.GetRegistry(), Builder: k.GetBuilder(), Network: k.GetNetwork(),
			Machine: where, Cluster: kubernetes.Kubectl{Shell: shell, Timers: clk},
		})
		if err != nil {
			return nil, err
		}
		out = append(out, res)
	}
	if m := r.GetMounts(); len(m) > 0 {
		res, err := mounts.New(m)
		if err != nil {
			return nil, err
		}
		out = append(out, res)
	}
	return out, nil
}

// orDefault is a program the config names, or the default one when it names none.
func orDefault(argv []string, program string) []string {
	if len(argv) == 0 {
		return []string{program}
	}
	return argv
}

// localScratch is where this machine converts an apptainer placement's images: the config's
// directory, or apptainer/ under the user's cache directory (XDG_CACHE_HOME, or ~/.cache).
func (p Process) localScratch(a *cliv1.ApptainerSettings) string {
	if dir := a.GetLocalScratchDir(); dir != "" {
		return dir
	}
	cache := p.Getenv("XDG_CACHE_HOME")
	if !path.IsAbs(cache) {
		cache = path.Join(p.Home, ".cache")
	}
	return path.Join(cache, "vibesys-cli", "apptainer")
}

// seconds is a wait the config gives in seconds, or the default when it gives none.
func seconds(s float64, otherwise time.Duration) time.Duration {
	if s > 0 {
		return time.Duration(s * float64(time.Second))
	}
	return otherwise
}
