"""Resolve interface alert targets against live inventory by stable IDs."""
from typing import Annotated, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


PortId = Annotated[int, Field(gt=0, le=9223372036854775807)]

# Discovered switchport mode (udt_port_state.port_mode, migrate-219). "not_access"
# keeps trunks and ports whose mode is unknown: an unknown port is never treated
# as an access port, so it stays covered.
PORT_MODES = ("trunk", "access", "not_access")
PORT_MODE_LABELS = {"trunk": "Trunk ports", "access": "Access ports", "not_access": "Not access ports"}


class InterfaceScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_ids: list[UUID] = Field(default_factory=list, max_length=250)
    group_ids: list[UUID] = Field(default_factory=list, max_length=250)
    interface_ids: list[PortId] = Field(default_factory=list, max_length=250)
    tag_ids: list[UUID] = Field(default_factory=list, max_length=250)
    port_mode: Optional[Literal["trunk", "access", "not_access"]] = None

    def stored(self):
        out = {k: list(dict.fromkeys(map(str, v))) for k, v in self.model_dump().items()
               if v and k != "port_mode"}
        if self.port_mode:
            out["port_mode"] = self.port_mode
        return out or None


def inventory_params(scope):
    params = {k: v for k, v in scope.items() if k != "port_mode"}
    return {**params, "interface_ids": [int(i) for i in scope.get("interface_ids", [])]}


def without_port_mode(scope):
    """The same selection with the port mode filter dropped (preview breakdown)."""
    return {k: v for k, v in (scope or {}).items() if k != "port_mode"}


def _port_mode_clause(mode):
    has = ("EXISTS (SELECT 1 FROM udt_port_state ps WHERE ps.device_id = di.device_id "
           "AND ps.if_index = di.if_index AND ps.port_mode = '{}')")
    if mode == "trunk":
        return has.format("trunk")
    if mode == "access":
        return has.format("access")
    if mode == "not_access":
        return "NOT " + has.format("access")
    return None


def inventory_query(scope):
    # Any selected value within a field; all populated fields must match.
    clauses = ["di.monitored"]
    mode = _port_mode_clause(scope.get("port_mode"))
    if mode:
        clauses.append(mode)
    if scope.get("device_ids"):
        clauses.append("d.id = ANY(CAST(:device_ids AS uuid[]))")
    if scope.get("interface_ids"):
        clauses.append("di.id = ANY(CAST(:interface_ids AS bigint[]))")
    if scope.get("group_ids"):
        clauses.append("""(d.group_id = ANY(CAST(:group_ids AS uuid[])) OR EXISTS
            (SELECT 1 FROM device_group_member_closure c WHERE c.asset_kind = 'device'
             AND c.asset_id = d.id AND c.group_id = ANY(CAST(:group_ids AS uuid[]))))""")
    if scope.get("tag_ids"):
        clauses.append("""EXISTS (SELECT 1 FROM tags t WHERE t.module = 'network' AND t.id = ANY(CAST(:tag_ids AS uuid[]))
            AND di.tags @> jsonb_build_array(t.name))""")
    return ("SELECT di.device_id, di.if_index FROM device_interfaces di JOIN devices d ON d.id = di.device_id "
            "WHERE " + " AND ".join(clauses))
