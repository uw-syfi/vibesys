package tpu_test

import (
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"
	"testing"

	"github.com/uw-syfi/vibesys/cli/internal/backend/tpu"
	"github.com/uw-syfi/vibesys/cli/internal/core"
)

// output is Script's output on a machine of the type with chips PCI devices of Google's, and the
// accel devices and VFIO groups of the numbers given.
func output(accelType string, chips int, accel, vfio []int) string {
	var b strings.Builder
	b.WriteString("==type==\n" + accelType + "\n==pci==\n")
	for i := range chips {
		fmt.Fprintf(&b, "/sys/bus/pci/devices/0000:00:%02x.0\n", i+4)
	}
	b.WriteString("==accel==\n")
	for _, n := range accel {
		fmt.Fprintf(&b, "/dev/accel%d\n", n)
	}
	b.WriteString("==vfio==\n")
	for _, n := range vfio {
		fmt.Fprintf(&b, "/dev/vfio/%d\n", n)
	}
	return b.String()
}

func upTo(n int) []int {
	out := make([]int, n)
	for i := range out {
		out[i] = i
	}
	return out
}

// For every chip count, a machine whose chips are accel devices and one whose chips are VFIO
// groups, listed in any order, are read as their chips and layout.
func TestTheFactsOfAMachineAreItsChipsAndHowTheyAppear(t *testing.T) {
	for chips := 1; chips <= 8; chips++ {
		got, err := tpu.Parse(output("v5litepod-8", chips, upTo(chips), nil))
		want := map[string]string{tpu.FactModel: "v5litepod-8", tpu.FactChips: fmt.Sprint(chips), tpu.FactDevices: tpu.DevicesAccel}
		if err != nil || !maps.Equal(got, want) {
			t.Errorf("%d accel chips: %v, %v, want %v", chips, got, err, want)
		}
		groups := upTo(chips)
		slices.Reverse(groups)
		got, err = tpu.Parse(output("v6e-8", chips, nil, groups))
		want = map[string]string{tpu.FactModel: "v6e-8", tpu.FactChips: fmt.Sprint(chips), tpu.FactDevices: tpu.DevicesVFIO}
		if err != nil || !maps.Equal(got, want) {
			t.Errorf("%d VFIO chips: %v, %v, want %v", chips, got, err, want)
		}
	}
}

func TestAMachineWithNoTypeIsOfAnUnknownType(t *testing.T) {
	got, err := tpu.Parse(output("", 4, upTo(4), nil))
	if err != nil || got[tpu.FactModel] != "unknown" {
		t.Errorf("Parse: %v, %v", got, err)
	}
}

func TestAMachineWhoseChipsCannotBeToldIsUnavailable(t *testing.T) {
	for name, out := range map[string]string{
		"no chip":                      output("v6e-8", 0, nil, nil),
		"nothing at all":               "",
		"fewer accel devices":          output("v5p-8", 4, upTo(3), nil),
		"accel devices with a gap":     output("v5p-8", 4, []int{0, 1, 2, 5}, nil),
		"fewer VFIO groups than chips": output("v6e-8", 8, nil, []int{0, 1}),
		"VFIO groups not of the chips": output("v6e-4", 4, nil, []int{11, 14, 17, 20}),
		"chips with no device":         output("v6e-8", 4, nil, nil),
	} {
		_, err := tpu.Parse(out)
		var f *core.Failure
		if !errors.As(err, &f) || f.Kind != core.FailureUnavailable {
			t.Errorf("%s: %v, want an unavailable failure", name, err)
		}
	}
}
