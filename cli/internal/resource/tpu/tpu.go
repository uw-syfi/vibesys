// Package tpu is the resource of Google Cloud TPU chips a placement gives, shared by chip: what
// [placements.<name>.resources.tpu] configures, and what a task of the tpu backend needs. The
// machine's chips 0 to count-1 are a pool, and each job is given an aligned block of them
// (core.TakeFor, core.ResourceKind.Blocks) by TPUDevices, its role: the chips' device nodes under
// docker, and the libtpu variables that confine a process to them, in a container and on the host.
//
// libtpu opens every chip it is shown and holds it until it exits; two processes never share a
// chip. Before a job's commands run, its environment runs the role's check (BusyScript), which
// opens each of the job's chips and refuses to start the job, naming the holders it can see, when
// one cannot be opened: a process the scheduler does not know of holds it.
package tpu

import (
	"context"
	"fmt"
	"maps"
	"regexp"

	"github.com/uw-syfi/vibesys/cli/internal/core"
	"github.com/uw-syfi/vibesys/cli/internal/resource"
)

// The facts the resource reads from Facts: the slice's type and the chip count, for its offer.
// They are the names the backend/tpu package reports.
const (
	factModel = "tpu_accelerator_type"
	factChips = "tpu_chip_count"
)

// Facts reads what identifies the TPU chips a job gets: the slice's type, the chip count and how
// the chips appear, as fingerprint facts. It fails with core.FailureUnavailable when it cannot read
// them.
type Facts interface {
	GPUFacts(ctx context.Context) (map[string]string, error)
	ProbeFacts(ctx context.Context) (map[string]string, error)
}

// Config configures New.
type Config struct {
	// Machine names whose chips these are: this machine ("local"), or an ssh placement's host.
	Machine string
	// Facts reads the chips for the fingerprint.
	Facts Facts
}

var machine = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.@-]*$`)

// TPU is the resource. Create it with New. Its chips are always a pool, which the scheduler counts
// by its size (TPUDevices): it claims nothing itself and attaches nothing, since the devices,
// variables and check a job gets depend on its chips.
type TPU struct{ cfg Config }

var _ resource.Resource = (*TPU)(nil)

// New returns the resource, or a core.FailureInvalidInput naming what is wrong.
func New(cfg Config) (*TPU, error) {
	switch {
	case !machine.MatchString(cfg.Machine):
		return nil, invalid("the machine %q is not a machine name", cfg.Machine)
	case cfg.Facts == nil:
		return nil, invalid("no reader of the TPU chips' facts")
	}
	return &TPU{cfg: cfg}, nil
}

// Kind implements resource.Resource.
func (*TPU) Kind() core.ResourceKind { return core.ResourceTPU }

// Claims implements resource.Resource: none, since the pool is counted by its size.
func (*TPU) Claims() []core.Claim { return nil }

// Fingerprint implements resource.Resource: the facts the reader gives, as they are.
func (r *TPU) Fingerprint(ctx context.Context) (map[string]string, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	facts, err := r.cfg.Facts.GPUFacts(ctx)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		f := core.AsFailure(err)
		return nil, &core.Failure{Kind: core.FailureUnavailable, Message: "tpu: " + f.Message}
	}
	for name, value := range facts {
		if !resource.FactName(name) || value == "" {
			return nil, &core.Failure{Kind: core.FailureInternal, Message: fmt.Sprintf("tpu: the reader named a fact %q=%q", name, value)}
		}
	}
	if len(facts) == 0 {
		return nil, &core.Failure{Kind: core.FailureInternal, Message: "tpu: the reader named no fact"}
	}
	return maps.Clone(facts), nil
}

// Attach implements resource.Resource: nothing. A job's devices, variables and check are its
// block's (TPUDevices.Container).
func (*TPU) Attach(ctx context.Context) (resource.Attachment, error) {
	if err := ctx.Err(); err != nil {
		return resource.Attachment{}, err
	}
	return resource.Attachment{}, nil
}

// Offers implements resource.Resource: the machine's TPU chips, of the model the slice's type
// names, from the same reader as the fingerprint.
func (r *TPU) Offers(ctx context.Context) ([]core.Accelerator, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	facts, err := r.cfg.Facts.ProbeFacts(ctx)
	if err != nil {
		return nil, err
	}
	offer, err := core.ParseAccelerator(core.VendorGoogle, facts[factModel], facts[factChips])
	if err != nil {
		return nil, err
	}
	return []core.Accelerator{offer}, nil
}

func invalid(format string, args ...any) error {
	return &core.Failure{Kind: core.FailureInvalidInput, Message: "tpu: " + fmt.Sprintf(format, args...)}
}
