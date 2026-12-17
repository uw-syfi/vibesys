package wire

import (
	"fmt"

	cliv1 "github.com/uw-syfi/vibesys/cli/gen/vibesys/cli/v1"
	"github.com/uw-syfi/vibesys/cli/internal/core"
)

func invalid(format string, args ...any) *core.Failure {
	return &core.Failure{Kind: core.FailureInvalidInput, Message: fmt.Sprintf(format, args...)}
}

// jobStates pairs each domain state with its contract value. Both directions read this table, so
// they cannot disagree.
var jobStates = []struct {
	domain core.JobState
	wire   cliv1.JobState
}{
	{core.JobQueued, cliv1.JobState_JOB_STATE_QUEUED},
	{core.JobRunning, cliv1.JobState_JOB_STATE_RUNNING},
	{core.JobSucceeded, cliv1.JobState_JOB_STATE_SUCCEEDED},
	{core.JobFailed, cliv1.JobState_JOB_STATE_FAILED},
	{core.JobCancelled, cliv1.JobState_JOB_STATE_CANCELLED},
	{core.JobLost, cliv1.JobState_JOB_STATE_LOST},
}

// JobState returns the contract's value for a state, or unspecified for a state it does not name.
func JobState(s core.JobState) cliv1.JobState {
	for _, p := range jobStates {
		if p.domain == s {
			return p.wire
		}
	}
	return cliv1.JobState_JOB_STATE_UNSPECIFIED
}

// ToJobState returns the domain state for the contract's value, or invalid_input naming field.
func ToJobState(field string, s cliv1.JobState) (core.JobState, error) {
	for _, p := range jobStates {
		if p.wire == s {
			return p.domain, nil
		}
	}
	return "", invalid("%s: %s is not a job state", field, s)
}

var jobStages = []struct {
	domain core.JobStage
	wire   cliv1.JobStage
}{
	{core.StageBuild, cliv1.JobStage_JOB_STAGE_BUILD},
	{core.StageCheck, cliv1.JobStage_JOB_STAGE_CHECK},
	{core.StageMeasure, cliv1.JobStage_JOB_STAGE_MEASURE},
}

// JobStage returns the contract's value for a stage, or unspecified for none.
func JobStage(s core.JobStage) cliv1.JobStage {
	for _, p := range jobStages {
		if p.domain == s {
			return p.wire
		}
	}
	return cliv1.JobStage_JOB_STAGE_UNSPECIFIED
}

// ToJobStage returns the domain stage for the contract's value: none for unspecified, or invalid_input
// naming field for a value it does not know.
func ToJobStage(field string, s cliv1.JobStage) (core.JobStage, error) {
	if s == cliv1.JobStage_JOB_STAGE_UNSPECIFIED {
		return "", nil
	}
	for _, p := range jobStages {
		if p.wire == s {
			return p.domain, nil
		}
	}
	return "", invalid("%s: %s is not a job stage", field, s)
}

var jobKinds = []struct {
	domain core.JobKind
	wire   cliv1.JobKind
}{
	{core.JobCheck, cliv1.JobKind_JOB_KIND_CHECK},
	{core.JobCommand, cliv1.JobKind_JOB_KIND_COMMAND},
	{core.JobMeasure, cliv1.JobKind_JOB_KIND_MEASURE},
}

// JobKind returns the contract's value for a kind.
func JobKind(k core.JobKind) cliv1.JobKind {
	for _, p := range jobKinds {
		if p.domain == k {
			return p.wire
		}
	}
	return cliv1.JobKind_JOB_KIND_UNSPECIFIED
}

// ToJobKind returns the domain kind for the contract's value. Unspecified is the empty kind,
// which a filter reads as every kind.
func ToJobKind(field string, k cliv1.JobKind) (core.JobKind, error) {
	if k == cliv1.JobKind_JOB_KIND_UNSPECIFIED {
		return "", nil
	}
	for _, p := range jobKinds {
		if p.wire == k {
			return p.domain, nil
		}
	}
	return "", invalid("%s: %s is not a job kind", field, k)
}

var environmentKinds = []struct {
	domain core.EnvironmentKind
	wire   cliv1.EnvironmentKind
}{
	{core.EnvironmentAuto, cliv1.EnvironmentKind_ENVIRONMENT_KIND_UNSPECIFIED},
	{core.EnvironmentHost, cliv1.EnvironmentKind_ENVIRONMENT_KIND_HOST},
	{core.EnvironmentDocker, cliv1.EnvironmentKind_ENVIRONMENT_KIND_DOCKER},
}

// EnvironmentKind returns the contract's value for an environment kind. Auto is unspecified.
func EnvironmentKind(k core.EnvironmentKind) cliv1.EnvironmentKind {
	for _, p := range environmentKinds {
		if p.domain == k {
			return p.wire
		}
	}
	return cliv1.EnvironmentKind_ENVIRONMENT_KIND_UNSPECIFIED
}

// ToEnvironmentKind returns the domain kind for the contract's value.
func ToEnvironmentKind(field string, k cliv1.EnvironmentKind) (core.EnvironmentKind, error) {
	for _, p := range environmentKinds {
		if p.wire == k {
			return p.domain, nil
		}
	}
	return "", invalid("%s: %s is not an environment kind", field, k)
}

var backendKinds = []struct {
	domain core.BackendKind
	wire   cliv1.BackendKind
}{
	{core.BackendCPU, cliv1.BackendKind_BACKEND_KIND_CPU},
	{core.BackendCUDA, cliv1.BackendKind_BACKEND_KIND_CUDA},
	{core.BackendROCm, cliv1.BackendKind_BACKEND_KIND_ROCM},
	{core.BackendMetal, cliv1.BackendKind_BACKEND_KIND_METAL},
	{core.BackendTrainium, cliv1.BackendKind_BACKEND_KIND_TRAINIUM},
	{core.BackendTPU, cliv1.BackendKind_BACKEND_KIND_TPU},
}

// BackendKind returns the contract's value for a backend.
func BackendKind(k core.BackendKind) cliv1.BackendKind {
	for _, p := range backendKinds {
		if p.domain == k {
			return p.wire
		}
	}
	return cliv1.BackendKind_BACKEND_KIND_UNSPECIFIED
}

// ToBackendKind returns the domain backend for the contract's value.
func ToBackendKind(field string, k cliv1.BackendKind) (core.BackendKind, error) {
	for _, p := range backendKinds {
		if p.wire == k {
			return p.domain, nil
		}
	}
	return "", invalid("%s: %s is not a backend", field, k)
}

var dispositions = []struct {
	domain core.SubmitDisposition
	wire   cliv1.SubmitDisposition
}{
	{core.SubmitCreated, cliv1.SubmitDisposition_SUBMIT_DISPOSITION_CREATED},
	{core.SubmitJoined, cliv1.SubmitDisposition_SUBMIT_DISPOSITION_JOINED},
	{core.SubmitReused, cliv1.SubmitDisposition_SUBMIT_DISPOSITION_REUSED},
}

// SubmitDisposition returns the contract's value for a disposition.
func SubmitDisposition(d core.SubmitDisposition) cliv1.SubmitDisposition {
	for _, p := range dispositions {
		if p.domain == d {
			return p.wire
		}
	}
	return cliv1.SubmitDisposition_SUBMIT_DISPOSITION_UNSPECIFIED
}

var executionKinds = []struct {
	domain core.ExecKind
	wire   cliv1.ExecutionKind
}{
	{core.ExecExited, cliv1.ExecutionKind_EXECUTION_KIND_EXITED},
	{core.ExecTimedOut, cliv1.ExecutionKind_EXECUTION_KIND_TIMED_OUT},
	{core.ExecCancelled, cliv1.ExecutionKind_EXECUTION_KIND_CANCELLED},
	{core.ExecServiceNotReady, cliv1.ExecutionKind_EXECUTION_KIND_SERVICE_NOT_READY},
	{core.ExecServiceExited, cliv1.ExecutionKind_EXECUTION_KIND_SERVICE_EXITED},
}

// ExecutionKind returns the contract's value for how a command ended.
func ExecutionKind(k core.ExecKind) cliv1.ExecutionKind {
	for _, p := range executionKinds {
		if p.domain == k {
			return p.wire
		}
	}
	return cliv1.ExecutionKind_EXECUTION_KIND_UNSPECIFIED
}

// ToExecKind returns how a command ended for the contract's value at field. It refuses a value
// that says no ending, and one this build does not know, which a supervisor from a newer build may
// send: the caller reads either as an ending nobody saw, never a success.
func ToExecKind(field string, k cliv1.ExecutionKind) (core.ExecKind, error) {
	for _, p := range executionKinds {
		if p.wire == k {
			return p.domain, nil
		}
	}
	return "", invalid("%s: %s is no ending this build knows", field, k)
}

var cutCauses = []struct {
	domain core.CutCause
	wire   cliv1.CutCause
}{
	{core.CutSupervisorDied, cliv1.CutCause_CUT_CAUSE_SUPERVISOR_DIED},
	{core.CutRebooted, cliv1.CutCause_CUT_CAUSE_REBOOTED},
}

// CutCause returns the contract's value for a cut cause.
func CutCause(c core.CutCause) cliv1.CutCause {
	for _, p := range cutCauses {
		if p.domain == c {
			return p.wire
		}
	}
	return cliv1.CutCause_CUT_CAUSE_UNSPECIFIED
}

// ToCutCause returns the domain cause for the contract's value, or invalid_input naming field.
func ToCutCause(field string, c cliv1.CutCause) (core.CutCause, error) {
	for _, p := range cutCauses {
		if p.wire == c {
			return p.domain, nil
		}
	}
	return "", invalid("%s: %s is not a cut cause", field, c)
}

var grantSources = []struct {
	domain core.GrantSource
	wire   cliv1.GrantSource
}{
	{core.GrantByCLI, cliv1.GrantSource_GRANT_SOURCE_CLI},
	{core.GrantByCluster, cliv1.GrantSource_GRANT_SOURCE_SLURM},
}

// GrantSource returns the contract's value for who chose a grant's devices.
func GrantSource(s core.GrantSource) cliv1.GrantSource {
	for _, p := range grantSources {
		if p.domain == s {
			return p.wire
		}
	}
	return cliv1.GrantSource_GRANT_SOURCE_UNSPECIFIED
}

// ToGrantSource returns the domain source for the contract's value, or invalid_input naming field.
func ToGrantSource(field string, s cliv1.GrantSource) (core.GrantSource, error) {
	for _, p := range grantSources {
		if p.wire == s {
			return p.domain, nil
		}
	}
	return "", invalid("%s: %s is not who chose a grant's devices", field, s)
}

var resourceKinds = []struct {
	domain core.ResourceKind
	wire   cliv1.ResourceKind
}{
	{core.ResourceGPU, cliv1.ResourceKind_RESOURCE_KIND_GPU},
	{core.ResourceKubernetes, cliv1.ResourceKind_RESOURCE_KIND_KUBERNETES},
	{core.ResourceMounts, cliv1.ResourceKind_RESOURCE_KIND_MOUNTS},
	{core.ResourceROCm, cliv1.ResourceKind_RESOURCE_KIND_ROCM},
	{core.ResourceNeuron, cliv1.ResourceKind_RESOURCE_KIND_NEURON},
	{core.ResourceTPU, cliv1.ResourceKind_RESOURCE_KIND_TPU},
}

// ResourceKind returns the contract's value for a resource kind.
func ResourceKind(k core.ResourceKind) cliv1.ResourceKind {
	for _, p := range resourceKinds {
		if p.domain == k {
			return p.wire
		}
	}
	return cliv1.ResourceKind_RESOURCE_KIND_UNSPECIFIED
}

// ToResourceKind returns the domain kind for the contract's value, or invalid_input naming field.
func ToResourceKind(field string, k cliv1.ResourceKind) (core.ResourceKind, error) {
	for _, p := range resourceKinds {
		if p.wire == k {
			return p.domain, nil
		}
	}
	return "", invalid("%s: %s is not a resource kind", field, k)
}
