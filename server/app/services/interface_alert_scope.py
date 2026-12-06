"""Resolve interface alert targets against live inventory by stable IDs."""
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


PortId = Annotated[int, Field(gt=0, le=9223372036854775807)]


class InterfaceScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_ids: list[UUID] = Field(default_factory=list, max_length=250)
    group_ids: list[UUID] = Field(default_factory=list, max_length=250)
    interface_ids: list[PortId] = Field(default_factory=list, max_length=250)
    tag_ids: list[UUID] = Field(default_factory=list, max_length=250)

    def stored(self):
        return {k: list(dict.fromkeys(map(str, v))) for k, v in self.model_dump().items() if v} or None


def inventory_params(scope):
    return {**scope, "interface_ids": [int(i) for i in scope.get("interface_ids", [])]}


def inventory_query(scope):
    # Any selected value within a field; all populated fields must match.
    clauses = ["di.monitored"]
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
