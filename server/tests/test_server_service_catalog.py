"""Name-pattern classification of server services (no database)."""

import pytest

from app.services.server_service_catalog import classify, per_user_template


@pytest.mark.parametrize(
    "name, display, expected",
    [
        # Windows built-ins reported by Windows 11 24H2 / Server 2025 servers (seen on .221, 2026-11-29).
        ("dcsvc", "Declared Configuration(DC) service", "os-component"),
        ("DoSvc", "Delivery Optimization", "os-component"),
        ("GameInputSvc", "GameInput Service", "os-component"),
        ("hpatchmon", "Hotpatch Monitoring Service", "os-component"),
        ("InventorySvc", "Inventory and Compatibility Appraisal service", "os-component"),
        ("LocalKdc", "Kerberos Local Key Distribution Center", "os-component"),
        ("McpManagementService", "McpManagementService", "os-component"),
        ("NaturalAuthentication", "Natural Authentication", "os-component"),
        ("PrintDeviceConfigurationService", "Print Device Configuration Service", "os-component"),
        ("PrintScanBrokerService", "PrintScanBrokerService", "os-component"),
        ("refsdedupsvc", "ReFS Dedup Service", "os-component"),
        ("TextInputManagementService", "Text Input Management Service", "os-component"),
        ("WarpJITSvc", "WarpJITSvc", "os-component"),
        ("WSAIFabricSvc", "WSAIFabricSvc", "os-component"),
        ("ZTHELPER", "ZTDNS Helper service", "os-component"),
        ("RSoPProv", "Resultant Set of Policy Provider", "os-component"),
        ("sacsvr", "Special Administration Console Helper", "os-component"),
        ("ADPSvc", "Aggregated Data Platform Service", "os-component"),
        ("AssignedAccessManagerSvc", "AssignedAccessManager Service", "os-component"),
        ("HgClientService", "Host Guardian Client Service", "os-component"),
        ("IpxlatCfgSvc", "IP Translation Configuration Service", "os-component"),
        ("McmSvc", "Mobile Connectivity Management Service", "os-component"),
        ("PeerDistSvc", "BranchCache", "os-component"),
        ("WwanSvc", "WWAN AutoConfig", "os-component"),
        # Recognised products that are not part of the operating system.
        ("BDESVC", "BitLocker Drive Encryption Service", "security"),
        ("aspnet_state", "ASP.NET State Service", "web-server"),
        ("RustDesk", "RustDesk Service", "remote-access"),
        ("ZeroTierOneService", "ZeroTier One", "network"),
        ("GoogleChromeElevationService", "Google Chrome Elevation Service (GoogleChromeElevationService)", "update"),
        # Earlier classifications stay as they were.
        ("MSSQLSERVER", "SQL Server (MSSQLSERVER)", "database"),
        ("SQLWriter", "SQL Server VSS Writer", "database"),
        ("VSS", "Volume Shadow Copy", "backup"),
        ("Dnscache", "DNS Client", "os-component"),
        ("DNS", "DNS Server", "network"),
        ("kdc", "Kerberos Key Distribution Center", "directory"),
        ("Spooler", "Print Spooler", "file-print"),
        ("edgeupdate", "Microsoft Edge Update Service (edgeupdate)", "update"),
        ("postgresql", "postgresql", "database"),
        # In-house applications and unknown names are not guessed.
        ("erp-worker", "erp-worker", "other"),
        ("ordering-api", "ordering-api", "other"),
        ("IsolationSession", "IsolationSession", "other"),
    ],
)
def test_classify(name, display, expected):
    assert classify(name, display) == expected


def test_new_os_names_are_exact_not_prefixes():
    # "dosvc" must not swallow a vendor service that merely starts with the same letters.
    assert classify("DoSvcHelperForAcme", "Acme helper") == "other"
    assert classify("LocalKdcProxy", "Acme proxy") == "other"


def test_per_user_template():
    assert per_user_template("CDPUserSvc_4f3a1") == "CDPUserSvc"
    assert per_user_template("Agent_2023") is None
