package model

import (
	"encoding/json"
	"time"
)

const AgentVersion = "1.19.3"

var AgentCapabilities = []string{
	"event_details_v1",
	"network_capture_v1",
	"capture_stop_v1",
	"interface_traffic_v1",
	"apm_status_v1",
	"apm_gateway_v1",
	"apm_runtime_discovery_v1",
	"apm_iis_instrumentation_v1",
	"apm_windows_service_instrumentation_v1",
	"apm_runtime_health_v1",
	"clone_identity_assignment_v1",
	// set_monitoring_profile: switch between server monitoring and APM,
	// installing or removing the APM components as needed.
	"monitoring_profile_v1",
	// collection_status_v1: the heartbeat carries a Collection block (per
	// collector status, data loss counters, missing event channels,
	// prerequisites and the time source).
	"collection_status_v1",
	// event_filter_v2: event-log filters may also name a provider, excluded
	// event IDs, one EventData field and message text. The appliance sends
	// such filters only to agents with this flag (older agents would ignore
	// the conditions and collect more than asked).
	"event_filter_v2",
}

type Metric struct {
	Kind      string         `json:"kind"`
	Timestamp time.Time      `json:"timestamp"`
	Data      map[string]any `json:"data"`
}

type EventSummary struct {
	Channel   string            `json:"channel"`
	Level     string            `json:"level"`
	Count     int               `json:"count"`
	Since     time.Time         `json:"since"`
	Labels    map[string]string `json:"labels,omitempty"`
	LastError string            `json:"last_error,omitempty"`
}

type Batch struct {
	AgentID       string         `json:"agent_id"`
	ServerID      string         `json:"server_id"`
	BatchID       string         `json:"batch_id"`
	SequenceStart uint64         `json:"sequence_start"`
	SequenceEnd   uint64         `json:"sequence_end"`
	ConfigHash    string         `json:"config_hash,omitempty"`
	AgentVersion  string         `json:"agent_version"`
	CollectedAt   time.Time      `json:"collected_at"`
	SentAt        time.Time      `json:"sent_at,omitempty"`
	Metrics       []Metric       `json:"metrics"`
	Inventory     map[string]any `json:"inventory,omitempty"`
	Events        []EventSummary `json:"events,omitempty"`
	Health        Health         `json:"health,omitempty"`
}

type Health struct {
	Status               string            `json:"status"`
	LastConfigTime       *time.Time        `json:"last_config_time,omitempty"`
	LastSuccessfulUpload *time.Time        `json:"last_successful_upload,omitempty"`
	QueueDepth           int               `json:"queue_depth"`
	SpoolBytes           int64             `json:"spool_bytes"`
	CollectorErrors      map[string]string `json:"collector_errors,omitempty"`
	UploadError          string            `json:"upload_error,omitempty"`
	ConfigError          string            `json:"config_error,omitempty"`
}

type Heartbeat struct {
	Version          string             `json:"version"`
	Capabilities     []string           `json:"capabilities,omitempty"`
	UptimeSeconds    int64              `json:"uptime_seconds,omitempty"`
	QueueDepth       int                `json:"queue_depth,omitempty"`
	SpoolBytes       int64              `json:"spool_bytes,omitempty"`
	ConfigHash       string             `json:"config_hash,omitempty"`
	ConfigApplyError string             `json:"config_apply_error,omitempty"`
	APM              *AgentAPMHeartbeat `json:"apm,omitempty"`
	// Update reports the progress of a controller-requested upgrade.
	Update *UpdateStatus `json:"update,omitempty"`
	// PackageFlavor is "core" (server monitoring) or "full" (with APM).
	PackageFlavor string `json:"package_flavor,omitempty"`
	// MonitoringProfile is infrastructure, apm or combined.
	MonitoringProfile string `json:"monitoring_profile,omitempty"`
	// Collection is absent from agents before 1.15.0 (collection_status_v1).
	Collection *CollectionStatus `json:"collection,omitempty"`
}

// CollectionStatus is the agent's own account of its collection: what each
// collector last did, what data it lost and why, event channels that do not
// exist, host settings that data depends on, and the time source.
type CollectionStatus struct {
	Collectors      map[string]CollectorStatus `json:"collectors"`
	Losses          LossCounters               `json:"losses"`
	MissingChannels []string                   `json:"missing_channels"`
	// Prerequisites and TimeSource are checked every 15 minutes; CheckedAt is
	// when. Nil CheckedAt: not checked yet.
	Prerequisites []Prerequisite `json:"prerequisites"`
	TimeSource    *TimeSource    `json:"time_source,omitempty"`
	CheckedAt     *time.Time     `json:"checked_at,omitempty"`
}

// CollectorStatus covers one collector since the agent started.
type CollectorStatus struct {
	LastRun     *time.Time `json:"last_run,omitempty"`
	LastSuccess *time.Time `json:"last_success,omitempty"`
	LastError   string     `json:"last_error,omitempty"`
	ErrorSince  *time.Time `json:"error_since,omitempty"`
	DurationMS  int64      `json:"duration_ms"`
	Runs        uint64     `json:"runs"`
	Failures    uint64     `json:"failures"`
}

// LossCounters count data the agent collected and never delivered, since
// Since (the agent's start). Each count is batches (one collection each).
type LossCounters struct {
	Since time.Time `json:"since"`
	// PayloadTooLarge: a collection over the payload limit, dropped.
	PayloadTooLarge uint64 `json:"payload_too_large"`
	// SpoolFull: a collection the spool refused (full or failing), dropped.
	// Windows event details are kept behind their checkpoint and re-read.
	SpoolFull uint64 `json:"spool_full"`
	// Pruned: queued batches deleted unsent by the spool's age or size limit.
	Pruned uint64 `json:"pruned"`
	// Quarantined: batches the appliance refused for good.
	Quarantined uint64     `json:"quarantined"`
	LastLossAt  *time.Time `json:"last_loss_at,omitempty"`
	LastLoss    string     `json:"last_loss,omitempty"`
}

// Prerequisite is one host setting collected data depends on. State is ok,
// missing or unknown (could not be read); the agent never changes it.
type Prerequisite struct {
	Key    string `json:"key"`
	State  string `json:"state"`
	Detail string `json:"detail,omitempty"`
}

// TimeSource is where the host takes its time from. Synchronized and
// LastSync are nil when they could not be read.
type TimeSource struct {
	Source       string     `json:"source,omitempty"`
	Type         string     `json:"type,omitempty"`
	Synchronized *bool      `json:"synchronized,omitempty"`
	LastSync     *time.Time `json:"last_sync,omitempty"`
	Detail       string     `json:"detail,omitempty"`
}

type APMGatewayStatus struct {
	Listening bool   `json:"listening"`
	Healthy   bool   `json:"healthy"`
	Managed   bool   `json:"managed"`
	Version   string `json:"version,omitempty"`
	GRPCPort  int    `json:"grpc_port"`
	HTTPPort  int    `json:"http_port"`
}

// AgentAPMHeartbeat is local, endpoint-observed APM state sent to the
// appliance. It contains status only—never an ingest key or token.
type AgentAPMHeartbeat struct {
	Enabled           bool              `json:"enabled"`
	Profile           string            `json:"profile,omitempty"`
	Environment       string            `json:"environment,omitempty"`
	State             string            `json:"state,omitempty"`
	Gateway           APMGatewayStatus  `json:"gateway"`
	Discovered        int               `json:"discovered"`
	Instrumented      int               `json:"instrumented"`
	Failed            int               `json:"failed"`
	SpansForwarded1M  int               `json:"spans_forwarded_1m"`
	ExportErrors1M    int               `json:"export_errors_1m"`
	SpoolDepthSpans   int               `json:"spool_depth_spans"`
	SpoolBytes        int64             `json:"spool_bytes"`
	DroppedSpansTotal int64             `json:"dropped_spans_total"`
	Bundles           map[string]string `json:"bundles,omitempty"`
	LastError         string            `json:"last_error,omitempty"`
	CheckedAt         time.Time         `json:"checked_at"`
}

type HeartbeatResponse struct {
	OK             bool          `json:"ok"`
	ServerTime     time.Time     `json:"server_time"`
	ConfigETag     string        `json:"config_etag"`
	HasCommands    bool          `json:"has_commands"`
	DesiredVersion *string       `json:"desired_version"`
	Backpressure   *Backpressure `json:"backpressure"`
	APM            *APMStatus    `json:"apm,omitempty"`
	// AcceptsGzip is advertised by controllers that decompress agent uploads.
	AcceptsGzip bool `json:"accepts_gzip,omitempty"`
}

// APMStatus is a read-only appliance health snapshot. The local APM monitoring
// switch is separate and never changes appliance availability.
type APMStatus struct {
	Available          bool       `json:"available"`
	State              string     `json:"state"`
	ManagedBy          string     `json:"managed_by"`
	IngestPath         string     `json:"ingest_path"`
	QueueDepth         int        `json:"queue_depth"`
	QueueCapacity      int        `json:"queue_capacity"`
	AcceptedSpansTotal int64      `json:"accepted_spans_total"`
	RejectedSpansTotal int64      `json:"rejected_spans_total"`
	DroppedSpansTotal  int64      `json:"dropped_spans_total"`
	LastReceivedAt     *time.Time `json:"last_received_at,omitempty"`
	Message            string     `json:"message,omitempty"`
	CheckedAt          time.Time  `json:"checked_at"`
}

type Backpressure struct {
	RetryAfterSeconds int    `json:"retry_after_s"`
	Reason            string `json:"reason"`
}

type EnrollmentRequest struct {
	// PendingSecret proves that repeated tokenless registration polls come
	// from the same installation. It is generated locally and protected by
	// the operating system before being stored on disk.
	PendingSecret string         `json:"pending_secret"`
	AgentUID      string         `json:"agent_uid"`
	Hostname      string         `json:"hostname"`
	Platform      string         `json:"platform"`
	Version       string         `json:"version"`
	FQDN          string         `json:"fqdn,omitempty"`
	PrimaryIP     string         `json:"primary_ip,omitempty"`
	OSName        string         `json:"os_name,omitempty"`
	OSVersion     string         `json:"os_version,omitempty"`
	KernelOrBuild string         `json:"kernel_or_build,omitempty"`
	Architecture  string         `json:"architecture"`
	InstallID     string         `json:"install_id,omitempty"`
	Inventory     map[string]any `json:"inventory,omitempty"`
}

type EnrollmentResponse struct {
	AgentID                   string `json:"agent_id"`
	ServerID                  string `json:"server_id"`
	APIKey                    string `json:"api_key"`
	AssignedAgentUID          string `json:"assigned_agent_uid"`
	AuthorizationState        string `json:"authorization_state"`
	HeartbeatIntervalSeconds  int    `json:"heartbeat_interval_s"`
	ConfigPollIntervalSeconds int    `json:"config_poll_interval_s"`
	UploadIntervalSeconds     int    `json:"upload_interval_s"`
	PolicyID                  string `json:"policy_id"`
}

type AgentConfigResponse struct {
	ConfigVersion     int              `json:"config_version"`
	PolicyID          string           `json:"policy_id"`
	ETag              string           `json:"etag"`
	MetricIntervalS   int              `json:"metric_interval_s"`
	UploadIntervalS   int              `json:"upload_interval_s"`
	ProcessTopN       int              `json:"process_top_n"`
	ServiceWatchlist  []string         `json:"service_watchlist"`
	ProcessWatchlist  []string         `json:"process_watchlist"`
	EventLogFilters   []EventLogFilter `json:"event_log_filters"`
	DiskIgnore        []string         `json:"disk_ignore"`
	NetworkIgnore     []string         `json:"network_ignore"`
	CardinalityLimits IntMap           `json:"cardinality_limits"`
	// ProcessExecution is sent only to agents announcing process_exec_v1;
	// absent means the record is off.
	ProcessExecution *ProcessExecutionPolicy `json:"process_execution,omitempty"`
	// PatchInventory is sent only to agents announcing patch_inventory_v1;
	// absent means both lists are off.
	PatchInventory *PatchInventoryPolicy `json:"patch_inventory,omitempty"`
	// FileIntegrity is sent only to agents announcing file_integrity_v1 while
	// the policy turns it on; absent means off.
	FileIntegrity *FileIntegrityPolicy   `json:"file_integrity,omitempty"`
	FeatureFlags  BoolMap                `json:"feature_flags"`
	UpdateRing    string                 `json:"update_ring"`
	Signature     *string                `json:"signature"`
	SignedAt      time.Time              `json:"signed_at"`
	Raw           map[string]interface{} `json:"-"`
}

type EventLogFilter struct {
	Channel    string           `json:"channel" yaml:"channel"`
	Levels     []string         `json:"levels" yaml:"levels"`
	IDs        []int            `json:"ids,omitempty" yaml:"ids,omitempty"`
	Provider   string           `json:"provider,omitempty" yaml:"provider,omitempty"`
	ExcludeIDs []int            `json:"exclude_ids,omitempty" yaml:"exclude_ids,omitempty"`
	Field      *EventFieldMatch `json:"field,omitempty" yaml:"field,omitempty"`
	Message    string           `json:"message,omitempty" yaml:"message,omitempty"`
}

// EventFieldMatch is an exact match on one named EventData field.
type EventFieldMatch struct {
	Name  string `json:"name" yaml:"name"`
	Value string `json:"value" yaml:"value"`
}

type ResultsResponse struct {
	OK           bool          `json:"ok"`
	Accepted     int           `json:"accepted"`
	Rejected     int           `json:"rejected"`
	Duplicates   int           `json:"duplicates"`
	Backpressure *Backpressure `json:"backpressure"`
	Errors       []string      `json:"errors"`
}

type CommandPoll struct {
	HasCommands bool      `json:"has_commands"`
	Commands    []Command `json:"commands"`
}

type Command struct {
	ID        string         `json:"id"`
	Command   string         `json:"command"`
	Params    map[string]any `json:"params"`
	ExpiresAt *time.Time     `json:"expires_at"`
}

type CommandResult struct {
	Success      bool           `json:"success"`
	Output       map[string]any `json:"output,omitempty"`
	ErrorMessage string         `json:"error_message,omitempty"`
}

// NetworkCaptureUpload streams flows from an in-progress or finished capture.
type NetworkCaptureUpload struct {
	CaptureID      string                    `json:"capture_id"`
	AgentID        string                    `json:"agent_id"`
	ServerID       string                    `json:"server_id"`
	Status         string                    `json:"status"` // running | completed | cancelled | failed
	Interface      string                    `json:"interface,omitempty"`
	StartedAt      time.Time                 `json:"started_at"`
	EndsAt         time.Time                 `json:"ends_at"`
	Samples        int                       `json:"samples"`
	Truncated      bool                      `json:"truncated"`
	BytesAvailable bool                      `json:"bytes_available"`
	Note           string                    `json:"note,omitempty"`
	ErrorMessage   string                    `json:"error_message,omitempty"`
	Flows          []NetworkFlow             `json:"flows"`
	Interfaces     []NetworkInterfaceTraffic `json:"interfaces,omitempty"`
}

type NetworkFlow struct {
	Protocol      string    `json:"protocol"`
	Kind          string    `json:"kind"`
	Direction     string    `json:"direction"`
	LocalIP       string    `json:"local_ip"`
	LocalPort     uint32    `json:"local_port"`
	RemoteIP      string    `json:"remote_ip"`
	RemotePort    uint32    `json:"remote_port"`
	PID           int32     `json:"pid"`
	ProcessName   string    `json:"process_name"`
	ServiceName   string    `json:"service_name,omitempty"`
	State         string    `json:"state"`
	BytesSent     uint64    `json:"bytes_sent"`
	BytesReceived uint64    `json:"bytes_received"`
	BytesKnown    bool      `json:"bytes_known"`
	FirstSeen     time.Time `json:"first_seen"`
	LastSeen      time.Time `json:"last_seen"`
	Samples       int       `json:"samples"`
}

// NetworkInterfaceTraffic is total interface traffic observed during a
// capture window. Flow rows remain local/remote socket observations; these
// counters are the authoritative all-protocol totals for interface usage.
type NetworkInterfaceTraffic struct {
	Interface            string    `json:"interface"`
	InterfaceIndex       uint32    `json:"interface_index,omitempty"`
	Timestamp            time.Time `json:"timestamp"`
	RXBytes              uint64    `json:"rx_bytes"`
	TXBytes              uint64    `json:"tx_bytes"`
	RXBPS                float64   `json:"rx_bps"`
	TXBPS                float64   `json:"tx_bps"`
	PeakRXBPS            float64   `json:"peak_rx_bps"`
	PeakTXBPS            float64   `json:"peak_tx_bps"`
	LinkSpeedBPS         uint64    `json:"link_speed_bps,omitempty"`
	ReceiveLinkSpeedBPS  uint64    `json:"receive_link_speed_bps,omitempty"`
	TransmitLinkSpeedBPS uint64    `json:"transmit_link_speed_bps,omitempty"`
	RXUtilizationPct     float64   `json:"rx_utilization_pct,omitempty"`
	TXUtilizationPct     float64   `json:"tx_utilization_pct,omitempty"`
}

type DiagnosticsRequest struct {
	AgentID      string `json:"agent_id"`
	FileName     string `json:"file_name"`
	FileSize     int64  `json:"file_size"`
	SHA256       string `json:"sha256"`
	DiagnosticID string `json:"diagnostic_id,omitempty"`
	Notes        string `json:"notes,omitempty"`
}

type Status struct {
	AgentID                  string             `json:"agent_id"`
	ServerID                 string             `json:"server_id"`
	ControllerURL            string             `json:"controller_url"`
	AgentVersion             string             `json:"agent_version"`
	StartedAt                time.Time          `json:"started_at"`
	LastCollection           *time.Time         `json:"last_collection,omitempty"`
	LastHeartbeat            *time.Time         `json:"last_heartbeat,omitempty"`
	LastHeartbeatError       string             `json:"last_heartbeat_error,omitempty"`
	LastUpload               *time.Time         `json:"last_upload,omitempty"`
	LastUploadError          string             `json:"last_upload_error,omitempty"`
	LastConfigPoll           *time.Time         `json:"last_config_poll,omitempty"`
	LastConfigError          string             `json:"last_config_error,omitempty"`
	QueueDepth               int                `json:"queue_depth"`
	SpoolBytes               int64              `json:"spool_bytes"`
	QuarantinedBatches       int                `json:"quarantined_batches"`
	QuarantinedBytes         int64              `json:"quarantined_bytes"`
	QuarantinedOriginalBytes int64              `json:"quarantined_original_bytes"`
	NextUploadRetryAt        *time.Time         `json:"next_upload_retry_at,omitempty"`
	CollectorErrors          map[string]string  `json:"collector_errors,omitempty"`
	Enrolled                 bool               `json:"enrolled"`
	AuthState                string             `json:"auth_state,omitempty"` // ok | unenrolled | unauthorized
	ClockSkewSeconds         float64            `json:"clock_skew_seconds,omitempty"`
	NextRetryAt              *time.Time         `json:"next_retry_at,omitempty"`
	UpgradeState             string             `json:"upgrade_state,omitempty"`
	Update                   *UpdateStatus      `json:"update,omitempty"`
	APM                      *APMStatus         `json:"apm,omitempty"`
	LocalAPM                 *AgentAPMHeartbeat `json:"local_apm,omitempty"`
}

// UpdateStatus is the agent's view of a controller-requested upgrade.
// State is one of requested, downloading, installing, succeeded or failed.
type UpdateStatus struct {
	// Kind is "upgrade" or "profile" (a monitoring-profile change).
	Kind          string    `json:"kind,omitempty"`
	State         string    `json:"state"`
	TargetVersion string    `json:"target_version"`
	TargetFlavor  string    `json:"target_flavor,omitempty"`
	TargetProfile string    `json:"target_profile,omitempty"`
	FromVersion   string    `json:"from_version,omitempty"`
	Error         string    `json:"error,omitempty"`
	UpdatedAt     time.Time `json:"updated_at"`
}

// IntMap and BoolMap decode a JSON object keeping only values of their type.
// Before 1.16.0 one other value (the appliance's "event_filter_mode": "add")
// failed the whole config response and the agent silently kept its old
// policy; a value it does not understand must never cost it the policy. A
// null is no value: the key is left out, never read as 0 or false.
type IntMap map[string]int

func (m *IntMap) UnmarshalJSON(data []byte) error {
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(data, &raw); err != nil {
		return err
	}
	out := make(IntMap, len(raw))
	for k, v := range raw {
		var n *int
		if json.Unmarshal(v, &n) == nil && n != nil {
			out[k] = *n
		}
	}
	*m = out
	return nil
}

type BoolMap map[string]bool

func (m *BoolMap) UnmarshalJSON(data []byte) error {
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(data, &raw); err != nil {
		return err
	}
	out := make(BoolMap, len(raw))
	for k, v := range raw {
		var b *bool
		if json.Unmarshal(v, &b) == nil && b != nil {
			out[k] = *b
		}
	}
	*m = out
	return nil
}

// FileIntegrityPolicy is the controller's file integrity policy (see
// config.FileIntegrityConfig).
type FileIntegrityPolicy struct {
	IISSites           bool                `json:"iis_sites,omitempty"`
	Enabled            bool                `json:"enabled"`
	Paths              []FileIntegrityPath `json:"paths"`
	Exclude            []string            `json:"exclude"`
	MaxFiles           int                 `json:"max_files"`
	HashBytesPerMinute int64               `json:"hash_bytes_per_minute"`
	MaxFileBytes       int64               `json:"max_file_bytes"`
}

// FileIntegrityPath is one watched folder.
type FileIntegrityPath struct {
	Path      string `json:"path"`
	Recursive bool   `json:"recursive"`
}

// PatchInventoryPolicy turns the update and scheduled task lists on.
type PatchInventoryPolicy struct {
	Updates        bool `json:"updates"`
	ScheduledTasks bool `json:"scheduled_tasks"`
}

// ProcessExecutionPolicy is the controller's process execution record policy
// (see config.ProcessExecConfig).
type ProcessExecutionPolicy struct {
	Enabled     bool     `json:"enabled"`
	Sources     []string `json:"sources"`
	Exits       bool     `json:"exits"`
	CommandLine string   `json:"command_line"`
	Hash        bool     `json:"hash"`
	MaxEvents   int      `json:"max_events"`
	MaxBytes    int      `json:"max_bytes"`
}
