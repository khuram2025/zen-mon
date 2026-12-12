package collectors

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// The command-line contract with the appliance
// (scripts/dev/process-exec-contract/vectors.json): what the agent produces
// for each input. The appliance stores only lines of this grammar
// (process_executions.command_line_allowed) and must accept every output
// here. Regenerate with ZP_WRITE_VECTORS=1 after a deliberate change.
type execVector struct {
	Image       string `json:"image"`
	CommandLine string `json:"command_line"`
	Mode        string `json:"mode"`
	Output      string `json:"output"`
}

var execVectorInputs = []struct{ image, line string }{
	{`C:\Windows\System32\cmd.exe`, `cmd.exe /c "C:\secret dir\run.bat" --password=hunter2 https://user:pw@host/x?token=t 42`},
	{`C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe`, `powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -EncodedCommand SQBFAFgA`},
	{`C:\Program Files\My App\My App.exe`, `"C:\Program Files\My App\My App.exe" --config=C:\cfg.yml --port 8080 -v --token abc`},
	{`C:\Windows\System32\schtasks.exe`, `schtasks.exe /create /tn "Nightly" /tr C:\x.exe /sc daily /ru SYSTEM /rp Passw0rd /f`},
	{`C:\Windows\System32\msiexec.exe`, `msiexec.exe /i C:\pkg.msi /qn /norestart /log C:\l.txt PASSWORD=x`},
	{`C:\tools\tool.exe`, `tool.exe -pSECRET --zpmark=ZPMARK-1 /ZPMARK2 ZPMARK3 -x`},
	{`C:\tools\tool.exe`, "tool.exe \"unterminated"},
	{`C:\tools\tool.exe`, `tool.exe`},
	{``, `x.exe --debug`},
}

func TestExecCommandLineContract(t *testing.T) {
	path := filepath.Join("..", "..", "..", "scripts", "dev", "process-exec-contract", "vectors.json")
	var got []execVector
	for _, in := range execVectorInputs {
		for _, mode := range []string{execModeShape, execModeMasked} {
			got = append(got, execVector{in.image, in.line, mode, safeExecCommandLine(in.image, in.line, mode)})
		}
	}
	if os.Getenv("ZP_WRITE_VECTORS") == "1" {
		data, _ := json.MarshalIndent(got, "", "  ")
		if err := os.WriteFile(path, append(data, '\n'), 0o644); err != nil {
			t.Fatal(err)
		}
		return
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var want []execVector
	if err := json.Unmarshal(data, &want); err != nil {
		t.Fatal(err)
	}
	if len(want) != len(got) {
		t.Fatalf("%d vectors, agent produced %d: regenerate deliberately", len(want), len(got))
	}
	for i := range want {
		if want[i] != got[i] {
			t.Errorf("vector %d:\n want %+v\n  got %+v", i, want[i], got[i])
		}
	}
}
