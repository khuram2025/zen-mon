package collectors

import (
	"errors"
	"fmt"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"

	"zenplus-agent/internal/config"
)

// Filter conditions (event_filter_v2, agent 1.16.0). A provider, excluded
// event IDs and one EventData field become part of the event log XPath; a
// message condition is matched against the rendered message of detailed
// events, so summary counts skip such filters. The appliance validates the
// same limits (server/app/services/event_log_policy.py) and sends conditions
// only to agents that announce event_filter_v2.

var eventFieldNamePattern = regexp.MustCompile(`^[A-Za-z0-9_.-]+$`)

// xpathLiteralSafe reports whether s can sit inside a single-quoted XPath
// literal: no quote of either kind and no control characters.
func xpathLiteralSafe(s string) bool {
	for _, r := range s {
		if r == '\'' || r == '"' || unicode.IsControl(r) {
			return false
		}
	}
	return utf8.ValidString(s)
}

func validateEventFilterConditions(f config.EventLogFilter) error {
	if f.Provider != "" {
		if strings.TrimSpace(f.Provider) != f.Provider {
			return errors.New("provider has leading or trailing whitespace")
		}
		if len(f.Provider) > maxEventLogProviderBytes {
			return fmt.Errorf("provider is %d bytes; maximum is %d", len(f.Provider), maxEventLogProviderBytes)
		}
		if !xpathLiteralSafe(f.Provider) {
			return errors.New("provider contains a quote or control character")
		}
	}
	if len(f.ExcludeIDs) > 0 {
		if len(f.IDs) > 0 {
			return errors.New("event IDs and excluded event IDs cannot be combined")
		}
		if len(f.ExcludeIDs) > maxEventLogExcludeIDs {
			return fmt.Errorf("%d excluded event IDs; maximum is %d", len(f.ExcludeIDs), maxEventLogExcludeIDs)
		}
		for _, id := range f.ExcludeIDs {
			if id <= 0 || id > maxWindowsEventIdentifier {
				return fmt.Errorf("excluded event ID %d must be between 1 and %d", id, maxWindowsEventIdentifier)
			}
		}
	}
	if f.Field != nil {
		if f.Field.Name == "" || len(f.Field.Name) > maxEventLogFieldNameBytes || !eventFieldNamePattern.MatchString(f.Field.Name) {
			return fmt.Errorf("field name %q must be 1 to %d letters, digits, '_', '.' or '-'", f.Field.Name, maxEventLogFieldNameBytes)
		}
		if f.Field.Value == "" || len(f.Field.Value) > maxEventLogFieldValueBytes {
			return fmt.Errorf("field value must be 1 to %d bytes", maxEventLogFieldValueBytes)
		}
		if !xpathLiteralSafe(f.Field.Value) {
			return errors.New("field value contains a quote or control character")
		}
	}
	if f.Message != "" {
		n := utf8.RuneCountInString(f.Message)
		if strings.TrimSpace(f.Message) != f.Message || n < minEventLogMessageRunes || n > maxEventLogMessageRunes {
			return fmt.Errorf("message text must be %d to %d characters without leading or trailing spaces", minEventLogMessageRunes, maxEventLogMessageRunes)
		}
		for _, r := range f.Message {
			if unicode.IsControl(r) {
				return errors.New("message text contains a control character")
			}
		}
	}
	return nil
}

// filterSystemPredicates returns the System[...] predicates of one filter and
// level: base (level, and the time window for counts) plus the provider and
// either the event IDs (split across several queries, an event has one ID) or
// the exclusions (all in one query). A filter without conditions yields
// exactly the predicates of agents before 1.16.0, so its bookmarks stay valid.
func filterSystemPredicates(f config.EventLogFilter, base string) []string {
	if f.Provider != "" {
		base += " and Provider[@Name='" + f.Provider + "']"
	}
	if len(f.ExcludeIDs) > 0 {
		terms := make([]string, 0, len(f.ExcludeIDs))
		for _, id := range f.ExcludeIDs {
			terms = append(terms, fmt.Sprintf("EventID!=%d", id))
		}
		// Keep the exclusions in their own group. Windows rejects a long
		// flat conjunction with level, time, provider and field conditions.
		return []string{base + " and (" + strings.Join(terms, " and ") + ")"}
	}
	if len(f.IDs) == 0 {
		return []string{base}
	}
	var out []string
	for start := 0; start < len(f.IDs); start += eventIDsPerXPath {
		end := min(start+eventIDsPerXPath, len(f.IDs))
		terms := make([]string, 0, end-start)
		for _, id := range f.IDs[start:end] {
			terms = append(terms, fmt.Sprintf("EventID=%d", id))
		}
		out = append(out, base+" and ("+strings.Join(terms, " or ")+")")
	}
	return out
}

// filterDataPredicate is the EventData[...] predicate of the field condition.
func filterDataPredicate(f config.EventLogFilter) string {
	if f.Field == nil {
		return ""
	}
	return "Data[@Name='" + f.Field.Name + "']='" + f.Field.Value + "'"
}

func eventXPath(system, data string) string {
	x := "*[System[" + system + "]]"
	if data != "" {
		x += " and *[EventData[" + data + "]]"
	}
	return x
}

// messageMatches is the message condition: contained, ignoring case.
func messageMatches(needle string, message any) bool {
	if needle == "" {
		return true
	}
	text, _ := message.(string)
	return strings.Contains(strings.ToLower(text), strings.ToLower(needle))
}
