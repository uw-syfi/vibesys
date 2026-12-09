package wire_test

import (
	"errors"
	"math/rand/v2"
	"slices"
	"strings"
	"testing"

	"buf.build/gen/go/bufbuild/protovalidate/protocolbuffers/go/buf/validate"
	"buf.build/go/protovalidate"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/reflect/protoreflect"
	"google.golang.org/protobuf/reflect/protoregistry"

	cliv1 "github.com/uw-syfi/vibesys/cli/gen/vibesys/cli/v1"
	"github.com/uw-syfi/vibesys/cli/internal/core"
)

// commitField is a string field of the contract that names a commit and states a pattern for it.
type commitField struct {
	message  protoreflect.MessageType
	field    protoreflect.FieldDescriptor
	optional bool
}

func (f commitField) String() string { return string(f.field.FullName()) }

// namesACommit says whether a field's name says it holds a commit: "commit" and what ends in it,
// "against" (the commit a comparison is against) and every kind of "head" (of the result branch).
func namesACommit(name protoreflect.Name) bool {
	n := string(name)
	return n == "commit" || strings.HasSuffix(n, "_commit") || n == "against" || strings.HasSuffix(n, "_against") ||
		n == "head" || strings.HasSuffix(n, "_head")
}

// commitFields finds every commit field of the contract (proto/vibesys/cli/v1) that states a
// pattern, whatever message it is in.
func commitFields(t *testing.T) []commitField {
	t.Helper()
	// The package registers its files when it is linked; naming one of its types links it.
	_ = (*cliv1.ShowRequest)(nil)
	var out []commitField
	var walk func(protoreflect.MessageDescriptors)
	walk = func(messages protoreflect.MessageDescriptors) {
		for i := range messages.Len() {
			md := messages.Get(i)
			walk(md.Messages())
			for j := range md.Fields().Len() {
				fd := md.Fields().Get(j)
				if fd.Kind() != protoreflect.StringKind || fd.IsList() || fd.IsMap() || !namesACommit(fd.Name()) {
					continue
				}
				rules, _ := proto.GetExtension(fd.Options(), validate.E_Field).(*validate.FieldRules)
				if rules.GetString().GetPattern() == "" {
					continue
				}
				mt, err := protoregistry.GlobalTypes.FindMessageByName(md.FullName())
				if err != nil {
					t.Fatalf("the type of %s: %v", md.FullName(), err)
				}
				f := commitField{message: mt, field: fd}
				f.optional = accepts(t, f, "")
				out = append(out, f)
			}
		}
	}
	protoregistry.GlobalFiles.RangeFilesByPackage("vibesys.cli.v1", func(file protoreflect.FileDescriptor) bool {
		walk(file.Messages())
		return true
	})
	return out
}

// accepts says whether the field's rules take the value: whether protovalidate, which the daemon
// holds every request and every watched message to, finds nothing wrong with the field when it is
// set to the value. What it says of the message's other fields, left unset here, is not asked.
func accepts(t *testing.T, f commitField, value string) bool {
	t.Helper()
	m := f.message.New()
	m.Set(f.field, protoreflect.ValueOfString(value))
	err := protovalidate.Validate(m.Interface())
	if err == nil {
		return true
	}
	var broken *protovalidate.ValidationError
	if !errors.As(err, &broken) {
		t.Fatalf("validating %s: %v", f, err)
	}
	return !slices.ContainsFunc(broken.Violations, func(v *protovalidate.Violation) bool {
		return protovalidate.FieldPathString(v.Proto.GetField()) == string(f.field.Name())
	})
}

// candidateCommit draws a string that is often a full commit id of either object format and often
// just misses being one: a length next to 40 or 64, an upper-case or non-hex digit, a branch name.
func candidateCommit(r *rand.Rand) string {
	const hex, other = "0123456789abcdef", "ABCDEFghxyz-_ /."
	n := []int{0, 7, 12, 39, 40, 41, 52, 63, 64, 65, r.IntN(80)}[r.IntN(11)]
	b := make([]byte, n)
	for i := range b {
		b[i] = hex[r.IntN(len(hex))]
	}
	if n > 0 && r.IntN(3) == 0 {
		b[r.IntN(n)] = other[r.IntN(len(other))]
	}
	return string(b)
}

// Every commit field of the contract that states a pattern takes exactly what core.Commit takes, a
// full commit id of a repository of SHA-1 objects (40 digits) or of SHA-256 objects (64), and an
// optional field the empty string besides. The rule is stated once in Go (core.Commit.Valid) and once
// more in each field's pattern, and this holds the patterns to it: when they all said 40 digits, the
// daemon refused every commit of a repository of SHA-256 objects at the edge of every request.
func TestEveryCommitFieldOfTheContractTakesWhatCoreTakes(t *testing.T) {
	fields := commitFields(t)
	// The requests that name a commit (submit, jobs, show, compare, promote, frontier add, bound
	// declare, describe setup), the judgments and superseded jobs the daemon sends: twelve fields.
	if len(fields) < 12 {
		t.Fatalf("found %d commit fields with a pattern (%v), want at least the twelve the contract has", len(fields), fields)
	}
	sha1 := strings.Repeat("0123456789", 4)
	sha256 := strings.Repeat("abcdef0123456789", 4)
	r := rand.New(rand.NewPCG(5, 64))
	for _, f := range fields {
		for _, pinned := range []string{sha1, sha256} {
			if !accepts(t, f, pinned) {
				t.Errorf("%s refuses the full commit id %s", f, pinned)
			}
		}
		for range 400 {
			s := candidateCommit(r)
			want := core.Commit(s).Valid() || (s == "" && f.optional)
			if got := accepts(t, f, s); got != want {
				t.Fatalf("%s takes %q: %v, but core.Commit(%q).Valid() is %v", f, s, got, s, core.Commit(s).Valid())
			}
		}
	}
}
