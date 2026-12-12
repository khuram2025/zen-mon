package collectors

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/xml"
	"fmt"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"zenplus-agent/internal/config"
)

// The process execution record (1.17.0). Windows writes every process start
// to the Security log (4688, when Process Creation auditing is on) and, where
// Sysmon runs, to its operational log (event 1). Reading those logs with a
// bookmark records every start, however short-lived, independent of the
// top-N process sample. Exits (4689, Sysmon 5) are a policy option.
//
// Command lines never leave the agent raw. "shape" keeps the executable and
// option names only (as the process sample does); "masked" is an
// administrator opt-in that also keeps arguments that are paths or URLs
// without credentials. Secrets, other values and anything that cannot be
// parsed are redacted here, before the record is spooled.

const (
	execSourceSecurity = "security_4688"
	execSourceSysmon   = "sysmon_1"
	sysmonChannel      = "Microsoft-Windows-Sysmon/Operational"
	execKeyPrefix      = "exec:"

	execModeShape  = "shape"
	execModeMasked = "masked"

	// Limits of one record; values beyond them are cut (paths) or redacted
	// (command lines: a command line longer than this is not parsed).
	execMaxPathBytes        = 1024
	execMaxCommandLineInput = 8192
	execMaxCommandLineOut   = 2048
	execMaxArgs             = 64
	execMaxFieldBytes       = 256
)

// execQueries are the queries of the record, one per source, with their own
// bookmark keys (prefix exec:, separate from the event filters).
func execQueries(cfg config.ProcessExecConfig) []detailQuery {
	var out []detailQuery
	for _, source := range execSources(cfg) {
		channel, start, exit := "Security", 4688, 4689
		if source == execSourceSysmon {
			channel, start, exit = sysmonChannel, 1, 5
		}
		system := fmt.Sprintf("(EventID=%d)", start)
		if cfg.Exits {
			system = fmt.Sprintf("(EventID=%d or EventID=%d)", start, exit)
		}
		xpath := eventXPath(system, "")
		sum := sha256.Sum256([]byte(channel + "\x00" + xpath))
		out = append(out, detailQuery{Channel: channel, XPath: xpath, Key: execKeyPrefix + hex.EncodeToString(sum[:]),
			System: system, NoMessage: true, Source: source})
	}
	return out
}

// execSources keeps the known sources in a fixed order; none named means both.
func execSources(cfg config.ProcessExecConfig) []string {
	if len(cfg.Sources) == 0 {
		return []string{execSourceSecurity, execSourceSysmon}
	}
	var out []string
	for _, known := range []string{execSourceSecurity, execSourceSysmon} {
		for _, s := range cfg.Sources {
			if strings.EqualFold(strings.TrimSpace(s), known) {
				out = append(out, known)
				break
			}
		}
	}
	return out
}

func execCommandLineMode(cfg config.ProcessExecConfig) string {
	if cfg.CommandLine == execModeMasked {
		return execModeMasked
	}
	return execModeShape
}

type execEventXML struct {
	System struct {
		Provider struct {
			Name string `xml:"Name,attr"`
		} `xml:"Provider"`
		ID       int    `xml:"EventID"`
		RecordID uint64 `xml:"EventRecordID"`
		Time     struct {
			Value string `xml:"SystemTime,attr"`
		} `xml:"TimeCreated"`
		Channel string `xml:"Channel"`
	} `xml:"System"`
	Data []struct {
		Name  string `xml:"Name,attr"`
		Value string `xml:",chardata"`
	} `xml:"EventData>Data"`
}

// decodeExecEvent turns one rendered 4688/4689/Sysmon 1/5 event into a
// record. The command line is shaped or masked here; the raw text is never
// part of the result.
func decodeExecEvent(raw string, mode string) (map[string]any, error) {
	var ev execEventXML
	if err := xml.Unmarshal([]byte(raw), &ev); err != nil {
		return nil, err
	}
	if ev.System.RecordID == 0 || ev.System.Time.Value == "" {
		return nil, fmt.Errorf("event system fields missing")
	}
	f := map[string]string{}
	for _, d := range ev.Data {
		if d.Name != "" {
			f[d.Name] = d.Value
		}
	}
	channel := ev.System.Channel
	sum := sha256.Sum256([]byte(fmt.Sprintf("%s\x00%d\x00%s", strings.ToLower(channel), ev.System.RecordID, ev.System.Time.Value)))
	rec := map[string]any{
		"event_uid":  hex.EncodeToString(sum[:]),
		"event_time": ev.System.Time.Value,
		"record_id":  ev.System.RecordID,
		"event_id":   ev.System.ID,
	}
	var commandLine string
	switch {
	case strings.EqualFold(channel, "Security") && ev.System.ID == 4688:
		rec["source"], rec["action"] = execSourceSecurity, "start"
		rec["pid"] = hexOrDecimal(f["NewProcessId"])
		rec["parent_pid"] = hexOrDecimal(f["ProcessId"])
		rec["image"] = clip(f["NewProcessName"], execMaxPathBytes)
		rec["parent_image"] = clip(f["ParentProcessName"], execMaxPathBytes)
		// The new process's account is the target where Windows names one
		// (Windows 10 / Server 2016 and later), else the creator.
		user, sid, logon := f["TargetDomainName"], f["TargetUserSid"], f["TargetLogonId"]
		name := f["TargetUserName"]
		if name == "" || name == "-" {
			user, name, sid, logon = f["SubjectDomainName"], f["SubjectUserName"], f["SubjectUserSid"], f["SubjectLogonId"]
		}
		rec["user"] = clip(joinAccount(user, name), execMaxFieldBytes)
		rec["user_sid"] = clip(sid, 128)
		rec["logon_id"] = clip(logon, 32)
		rec["elevation"] = map[string]string{"%%1936": "default", "%%1937": "full", "%%1938": "limited"}[strings.TrimSpace(f["TokenElevationType"])]
		rec["integrity"] = integrityFromLabel(f["MandatoryLabel"])
		commandLine = f["CommandLine"]
	case strings.EqualFold(channel, "Security") && ev.System.ID == 4689:
		rec["source"], rec["action"] = execSourceSecurity, "exit"
		rec["pid"] = hexOrDecimal(f["ProcessId"])
		rec["image"] = clip(f["ProcessName"], execMaxPathBytes)
		rec["user"] = clip(joinAccount(f["SubjectDomainName"], f["SubjectUserName"]), execMaxFieldBytes)
		rec["user_sid"] = clip(f["SubjectUserSid"], 128)
		rec["logon_id"] = clip(f["SubjectLogonId"], 32)
		rec["exit_status"] = clip(f["Status"], 32)
	case strings.EqualFold(channel, sysmonChannel) && ev.System.ID == 1:
		rec["source"], rec["action"] = execSourceSysmon, "start"
		rec["pid"] = hexOrDecimal(f["ProcessId"])
		rec["parent_pid"] = hexOrDecimal(f["ParentProcessId"])
		rec["process_guid"] = clip(f["ProcessGuid"], 64)
		rec["parent_process_guid"] = clip(f["ParentProcessGuid"], 64)
		rec["image"] = clip(f["Image"], execMaxPathBytes)
		rec["parent_image"] = clip(f["ParentImage"], execMaxPathBytes)
		rec["user"] = clip(f["User"], execMaxFieldBytes)
		rec["logon_id"] = clip(f["LogonId"], 32)
		rec["integrity"] = strings.ToLower(clip(f["IntegrityLevel"], 32))
		if h := sysmonSHA256(f["Hashes"]); h != "" {
			rec["sha256"], rec["hash_status"], rec["hash_source"] = h, "ok", "sysmon"
		}
		commandLine = f["CommandLine"]
	case strings.EqualFold(channel, sysmonChannel) && ev.System.ID == 5:
		rec["source"], rec["action"] = execSourceSysmon, "exit"
		rec["pid"] = hexOrDecimal(f["ProcessId"])
		rec["process_guid"] = clip(f["ProcessGuid"], 64)
		rec["image"] = clip(f["Image"], execMaxPathBytes)
		rec["user"] = clip(f["User"], execMaxFieldBytes)
	default:
		return nil, fmt.Errorf("not a process execution event: %s %d", channel, ev.System.ID)
	}
	if rec["action"] == "start" {
		image, _ := rec["image"].(string)
		rec["command_line"] = safeExecCommandLine(image, commandLine, mode)
		rec["command_line_mode"] = mode
		if commandLine == "" {
			// 4688 carries the command line only when the "Include command
			// line in process creation events" policy is on.
			rec["command_line_mode"] = "absent"
			rec["command_line"] = ""
		}
	}
	return rec, nil
}

// hexOrDecimal reads 4688's hex process IDs ("0x1a2c") and Sysmon's decimal ones.
func hexOrDecimal(v string) uint64 {
	v = strings.TrimSpace(v)
	if strings.HasPrefix(strings.ToLower(v), "0x") {
		n, err := strconv.ParseUint(v[2:], 16, 64)
		if err == nil {
			return n
		}
		return 0
	}
	n, _ := strconv.ParseUint(v, 10, 64)
	return n
}

func joinAccount(domain, name string) string {
	domain, name = strings.TrimSpace(domain), strings.TrimSpace(name)
	if name == "" || name == "-" {
		return ""
	}
	if domain == "" || domain == "-" {
		return name
	}
	return domain + `\` + name
}

func integrityFromLabel(sid string) string {
	return map[string]string{
		"S-1-16-0": "untrusted", "S-1-16-4096": "low", "S-1-16-8192": "medium", "S-1-16-8448": "medium_plus",
		"S-1-16-12288": "high", "S-1-16-16384": "system", "S-1-16-20480": "protected",
	}[strings.ToUpper(strings.TrimSpace(sid))]
}

// sysmonSHA256 takes the SHA256 entry of Sysmon's "SHA1=…,MD5=…,SHA256=…".
func sysmonSHA256(hashes string) string {
	for _, part := range strings.Split(hashes, ",") {
		k, v, ok := strings.Cut(strings.TrimSpace(part), "=")
		if ok && strings.EqualFold(k, "SHA256") && len(v) == 64 {
			if _, err := hex.DecodeString(v); err == nil {
				return strings.ToLower(v)
			}
		}
	}
	return ""
}

func clip(v string, limit int) string {
	return truncateUTF8(strings.TrimSpace(v), limit)
}

func execImageName(image string) string {
	image = strings.TrimSpace(image)
	if i := strings.LastIndexAny(image, `\/`); i >= 0 {
		image = image[i+1:]
	}
	return image
}

// safeExecCommandLine is the only way a command line enters a record.
// Unparseable input (invalid UTF-8, control characters, unbalanced quotes,
// over the input limit) becomes the image name and [UNPARSEABLE]: never a
// raw fallback.
func safeExecCommandLine(image, commandLine, mode string) string {
	name := execImageName(image)
	if name == "" {
		name = "[IMAGE]"
	}
	argv, ok := splitWindowsCommandLine(commandLine)
	if !ok {
		return truncateUTF8(name+" [UNPARSEABLE]", execMaxCommandLineOut)
	}
	if mode != execModeMasked {
		return safeProcessCommandLine(name, argv)
	}
	parts := []string{name}
	args := []string{}
	if len(argv) > 1 {
		args = argv[1:]
	}
	if len(args) > execMaxArgs {
		args = args[:execMaxArgs]
	}
	redactNext := false
	for _, a := range args {
		if redactNext {
			parts = append(parts, "[REDACTED]")
			redactNext = false
			continue
		}
		out, takesNext := maskedArgument(a)
		parts = append(parts, out)
		redactNext = takesNext
	}
	return truncateUTF8(strings.Join(parts, " "), execMaxCommandLineOut)
}

// Option names a masked command line keeps (lower case, with their leading
// dash or slash). Any other option becomes [OPTION]: an attached value such as
// "-pSECRET" must never survive as an option "name". Single-letter options
// are kept too.
var execKnownOptions = map[string]bool{}

func init() {
	for _, o := range []string{
		"-noprofile", "-nop", "-noninteractive", "-noni", "-executionpolicy", "-ep", "-exec", "-windowstyle",
		"-command", "-file", "-nologo", "-sta", "-mta", "-version", "-inputformat", "-outputformat",
		"/quiet", "/norestart", "/passive", "/qn", "/qb", "/log", "/all", "/query", "/create", "/delete",
		"/run", "/end", "/change", "/tn", "/tr", "/sc", "/st", "/ru", "/mo", "/f", "/rl", "/it",
		"-jar", "-cp", "-classpath", "--version", "--help", "--config", "--service", "--verbose", "--profile",
		"-service", "-config", "-install", "-uninstall", "-start", "-stop",
	} {
		execKnownOptions[o] = true
	}
	for k := range safeProcessOptions {
		execKnownOptions[k] = true
	}
}

// Values kept as they are: fixed keywords that cannot carry a secret.
var execKnownValues = map[string]bool{
	"bypass": true, "unrestricted": true, "remotesigned": true, "allsigned": true, "restricted": true,
	"hidden": true, "minimized": true, "maximized": true, "normal": true, "true": true, "false": true,
	"yes": true, "no": true, "on": true, "off": true, "onstart": true, "onlogon": true, "onidle": true,
	"once": true, "minute": true, "hourly": true, "daily": true, "weekly": true, "monthly": true,
	"system": true, "highest": true, "limited": true, "text": true, "xml": true,
}

// Option names (lower case, no leading dashes/slash) whose value is a secret.
var execSensitiveNames = map[string]bool{
	"p": true, "pw": true, "pwd": true, "pass": true, "rp": true, "key": true, "sas": true,
	"sig": true, "pin": true, "otp": true, "cred": true, "creds": true, "session": true,
	"enc": true, "e": true, "ec": true, "encodedcommand": true, "encoded": true,
}

// Substrings that make an option name sensitive wherever they appear.
var execSensitiveWords = []string{"password", "passwd", "secret", "token", "apikey", "credential",
	"connectionstring", "connstr", "privatekey", "passphrase", "bearer", "cookie", "auth", "signature"}

// sensitiveExecOption reports whether an option name names a secret.
func sensitiveExecOption(name string) bool {
	n := strings.ToLower(strings.TrimLeft(name, "-/"))
	n = strings.NewReplacer("-", "", "_", "", ".", "").Replace(n)
	if n == "" {
		return false
	}
	if execSensitiveNames[n] || sensitiveProcessOptions["--"+n] || sensitiveProcessOptions["-"+n] {
		return true
	}
	for _, word := range execSensitiveWords {
		if strings.Contains(n, word) {
			return true
		}
	}
	return false
}

// keptOptionName reports whether a masked command line may show this option.
func keptOptionName(name string) bool {
	if !safeOptionName(name) {
		return false
	}
	bare := strings.TrimLeft(name, "-/")
	return len(bare) == 1 || execKnownOptions[strings.ToLower(name)]
}

// maskedArgument masks one argument in "masked" mode and says whether the
// next argument is this option's value (and so a secret).
func maskedArgument(a string) (string, bool) {
	if a == "" {
		return "[ARG]", false
	}
	isOption := strings.HasPrefix(a, "-") || (strings.HasPrefix(a, "/") && !looksLikeUnixPath(a))
	if isOption {
		name, value, hasValue := cutOptionValue(a)
		if sensitiveExecOption(name) && safeOptionName(name) {
			if hasValue {
				return name + "=[REDACTED]", false
			}
			return name, true
		}
		if !keptOptionName(name) {
			return "[OPTION]", false
		}
		if !hasValue {
			return name, false
		}
		return name + "=" + maskedValue(value), false
	}
	// KEY=value positional (environment-style): the key is shown only when
	// it names a secret (to say what was redacted), never the value.
	if k, _, ok := strings.Cut(a, "="); ok && safeOptionName(k) && !strings.ContainsAny(k, `\/:`) {
		if sensitiveExecOption(k) {
			return k + "=[REDACTED]", false
		}
		return "[VALUE]", false
	}
	return maskedValue(a), false
}

func cutOptionValue(a string) (string, string, bool) {
	for i, r := range a {
		if i > 0 && (r == '=' || r == ':') {
			return a[:i], a[i+1:], true
		}
	}
	return a, "", false
}

func safeOptionName(name string) bool {
	if len(name) == 0 || len(name) > 48 {
		return false
	}
	for i, r := range name {
		if r < 128 && (unicode.IsLetter(r) || unicode.IsDigit(r) || r == '_' || r == '.' || (r == '-' && i > 0) || ((r == '-' || r == '/') && i <= 1)) {
			continue
		}
		return false
	}
	return true
}

func looksLikeUnixPath(a string) bool {
	return strings.Count(a, "/") > 1
}

// maskedValue keeps a value only when it is a file path, a URL without
// credentials, query or fragment, or a fixed keyword. Everything else,
// numbers included (PINs, one-time codes), is a value we cannot tell from a
// secret: [VALUE].
func maskedValue(v string) string {
	if v == "" {
		return "[VALUE]"
	}
	if execKnownValues[strings.ToLower(v)] {
		return v
	}
	if u, ok := safeURL(v); ok {
		return u
	}
	if isPlainPath(v) {
		return truncateUTF8(v, execMaxPathBytes)
	}
	return "[VALUE]"
}

// isPlainPath: a drive or UNC path, or a relative path with a directory
// separator and a file name, with no characters that suggest embedded data.
func isPlainPath(v string) bool {
	if len(v) > execMaxPathBytes || strings.ContainsAny(v, "=;@?&|%<>\"'`$") {
		return false
	}
	drive := len(v) >= 3 && v[1] == ':' && (v[2] == '\\' || v[2] == '/') && unicode.IsLetter(rune(v[0]))
	unc := strings.HasPrefix(v, `\\`)
	relative := strings.ContainsAny(v, `\/`) && !strings.Contains(v, "://")
	if !(drive || unc || relative) {
		return false
	}
	base := execImageName(v)
	return base == "" || strings.Contains(base, ".") || drive || unc
}

// safeURL keeps scheme, host and path of an http(s)/ftp URL; a URL with
// user information, a query or a fragment is not kept (tokens live there).
func safeURL(v string) (string, bool) {
	lower := strings.ToLower(v)
	var scheme string
	for _, s := range []string{"https://", "http://", "ftp://"} {
		if strings.HasPrefix(lower, s) {
			scheme = s
		}
	}
	if scheme == "" || strings.ContainsAny(v, "@?#") || len(v) > execMaxPathBytes {
		return "", false
	}
	return v, true
}

// splitWindowsCommandLine splits like CommandLineToArgvW. It refuses
// (ok=false) input it should not guess at: over the limit, invalid UTF-8,
// control characters, or an unterminated quote.
func splitWindowsCommandLine(s string) ([]string, bool) {
	if len(s) > execMaxCommandLineInput || !utf8.ValidString(s) {
		return nil, false
	}
	for _, r := range s {
		if r < 0x20 && r != '\t' || r == 0x7f {
			return nil, false
		}
	}
	var args []string
	var cur strings.Builder
	inQuote, have := false, false
	backslashes := 0
	flush := func() {
		if have {
			args = append(args, cur.String())
		}
		cur.Reset()
		have = false
	}
	for _, r := range s {
		switch {
		case r == '\\':
			backslashes++
			have = true
			continue
		case r == '"':
			cur.WriteString(strings.Repeat(`\`, backslashes/2))
			if backslashes%2 == 1 {
				cur.WriteRune('"')
			} else {
				inQuote = !inQuote
			}
			backslashes = 0
			have = true
			continue
		}
		if backslashes > 0 {
			cur.WriteString(strings.Repeat(`\`, backslashes))
			backslashes = 0
		}
		if (r == ' ' || r == '\t') && !inQuote {
			flush()
			continue
		}
		cur.WriteRune(r)
		have = true
	}
	if backslashes > 0 {
		cur.WriteString(strings.Repeat(`\`, backslashes))
	}
	if inQuote {
		return nil, false
	}
	flush()
	return args, true
}

// execNow is the clock of the record's hash cache (a test seam).
var execNow = func() time.Time { return time.Now() }
