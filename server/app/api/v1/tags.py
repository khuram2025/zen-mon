"""Tag registry API.

CRUD for the `tags` catalog plus the consistency work a registry owes its
callers: renaming a tag rewrites it everywhere it is used, deleting strips it
everywhere. Assignments live as JSONB text arrays on the tagged rows and are
edited through each surface's own endpoints.

The set of places a tag can appear is declared once, in TAG_ARRAY_SURFACES
and TAG_SCOPE_COLUMNS in tag_service. That is deliberate: propagation used to
be two hand-written UPDATEs, so when alert_rules.scope_tag (migrate-077) and
service_check_maintenance.scope_tag were added nobody updated this file, and a
rename silently pointed those scopes at a name nothing carried any more —
matching no devices, with no error. Adding a tagged surface means adding a line
there, not remembering to. Since migrate-104 tags also gate visibility
(users.scope_tags), so a missed surface would be an authorization bug, not
just a cosmetic one.
"""

from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import scoping
from app.core.database import get_db
from app.core.security import get_current_user, user_has_permission
from app.models.user import User
from app.services.tag_service import (
    MAX_TAG_LEN, TAG_ARRAY_SURFACES, TAG_RENAME_ONLY_SURFACES, TAG_SCOPE_COLUMNS,
    adopt_device_tags, auto_color, MODULE_SURFACES, MODULE_PERMISSION, TagModule,
)

router = APIRouter(prefix="/tags", tags=["Tags"])

COLOR_RE = r"^#[0-9a-fA-F]{6}$"


def _rename_sql(table: str, col: str, kind: str) -> str:
    if kind == "jsonb":
        return f"""
            UPDATE {table} SET {col} = (
                SELECT COALESCE(jsonb_agg(DISTINCT
                           CASE WHEN LOWER(el) = LOWER(:old) THEN :new ELSE el END),
                       '[]'::jsonb)
                FROM jsonb_array_elements_text(COALESCE({table}.{col}, '[]'::jsonb)) el
            )
            WHERE EXISTS (
                SELECT 1 FROM jsonb_array_elements_text(COALESCE({table}.{col}, '[]'::jsonb)) el
                WHERE LOWER(el) = LOWER(:old))
        """
    return f"""
        UPDATE {table} SET {col} = (
            SELECT COALESCE(array_agg(DISTINCT
                       CASE WHEN LOWER(el) = LOWER(:old) THEN :new ELSE el END),
                   ARRAY[]::text[])
            FROM unnest({table}.{col}) el
        )
        WHERE EXISTS (
            SELECT 1 FROM unnest(COALESCE({table}.{col}, ARRAY[]::text[])) el
            WHERE LOWER(el) = LOWER(:old))
    """


def _strip_sql(table: str, col: str, kind: str) -> str:
    if kind == "jsonb":
        return f"""
            UPDATE {table} SET {col} = (
                SELECT COALESCE(jsonb_agg(el), '[]'::jsonb)
                FROM jsonb_array_elements_text(COALESCE({table}.{col}, '[]'::jsonb)) el
                WHERE LOWER(el) <> LOWER(:n)
            )
            WHERE EXISTS (
                SELECT 1 FROM jsonb_array_elements_text(COALESCE({table}.{col}, '[]'::jsonb)) el
                WHERE LOWER(el) = LOWER(:n))
        """
    return f"""
        UPDATE {table} SET {col} = (
            SELECT COALESCE(array_agg(el), ARRAY[]::text[])
            FROM unnest({table}.{col}) el
            WHERE LOWER(el) <> LOWER(:n)
        )
        WHERE EXISTS (
            SELECT 1 FROM unnest(COALESCE({table}.{col}, ARRAY[]::text[])) el
            WHERE LOWER(el) = LOWER(:n))
    """


async def _check_manage(db, user, module):
    permission = MODULE_PERMISSION.get(module)
    if not permission or not await user_has_permission(db, user, permission):
        raise HTTPException(403, "Permission to manage this module is required")


async def _check_references(db, *names):
    # Access and policy scopes still identify labels by name. A module edit must
    # never retarget another module's policy or grant access to another module.
    params = {"names": [n.lower() for n in names]}
    for table, col, _ in TAG_RENAME_ONLY_SURFACES:
        sql = f"SELECT 1 FROM {table} t, jsonb_array_elements_text(t.{col}) el WHERE lower(el)=ANY(CAST(:names AS text[])) LIMIT 1"
        if (await db.execute(text(sql), params)).first():
            raise HTTPException(409, "This name is referenced by an access scope. Review that scope before changing the tag.")
    for table, col, predicate in TAG_SCOPE_COLUMNS:
        sql = f"SELECT 1 FROM {table} WHERE lower({col})=ANY(CAST(:names AS text[]))"
        if predicate:
            sql += f" AND {predicate}"
        if (await db.execute(text(sql + " LIMIT 1"), params)).first():
            raise HTTPException(409, "This name is referenced by an alert rule or maintenance window. Review that scope before changing the tag.")


async def _change_assignments(db, module, name, new_name=None):
    for table, col, kind in TAG_ARRAY_SURFACES:
        if MODULE_SURFACES[table] == module:
            if new_name is None:
                await db.execute(text(_strip_sql(table, col, kind)), {"n": name})
            else:
                await db.execute(text(_rename_sql(table, col, kind)), {"old": name, "new": new_name})


class TagCreate(BaseModel):
    module: TagModule = "network"
    name: str = Field(..., min_length=1, max_length=MAX_TAG_LEN)
    color: Optional[str] = Field(default=None, pattern=COLOR_RE)
    description: Optional[str] = None


class TagUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=MAX_TAG_LEN)
    color: Optional[str] = Field(default=None, pattern=COLOR_RE)
    description: Optional[str] = None


class TagResponse(BaseModel):
    module: str
    id: UUID
    name: str
    color: Optional[str]
    description: Optional[str]
    device_count: int
    server_count: int
    service_count: int
    app_count: int
    link_count: int
    user_count: int
    maintenance_count: int


def _count_jsonb(table: str, col: str = "tags") -> str:
    return (f"(SELECT COUNT(*) FROM {table} _c WHERE EXISTS ("
            f"SELECT 1 FROM jsonb_array_elements_text(COALESCE(_c.{col}, '[]'::jsonb)) el"
            f" WHERE LOWER(el) = LOWER(t.name)))")


def _count_text(table: str, col: str = "tags") -> str:
    return (f"(SELECT COUNT(*) FROM {table} _c WHERE EXISTS ("
            f"SELECT 1 FROM unnest(COALESCE(_c.{col}, ARRAY[]::text[])) el"
            f" WHERE LOWER(el) = LOWER(t.name)))")


# All counts are case-insensitive on purpose: rows written before the
# registry existed may not match its spelling exactly.
_SELECT = f"""
    SELECT t.id, t.module, t.name, t.color, t.description,
           CASE WHEN t.module='network' THEN {_count_jsonb('devices')} ELSE 0 END                         AS device_count,
           CASE WHEN t.module='servers' THEN {_count_jsonb('servers')} ELSE 0 END                         AS server_count,
           CASE WHEN t.module='services' THEN {_count_text('service_checks')} ELSE 0 END                   AS service_count,
           CASE WHEN t.module='apm' THEN {_count_jsonb('apm_services')} ELSE 0 END                    AS app_count,
           CASE WHEN t.module='network' THEN {_count_jsonb('device_interfaces')} ELSE 0 END               AS link_count,
           {_count_jsonb('users', 'scope_tags')}             AS user_count,
           (SELECT COUNT(*) FROM device_maintenance m
             WHERE m.scope_type IN ('tag', 'server_tag')
               AND LOWER(m.scope_tag) = LOWER(t.name))       AS maintenance_count
    FROM tags t
"""


async def _tag_response(db: AsyncSession, tag_id: UUID) -> TagResponse:
    row = (await db.execute(
        text(_SELECT + " WHERE t.id = :id"), {"id": tag_id}
    )).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Tag not found")
    return TagResponse(**row)


@router.get("", response_model=list[TagResponse])
async def list_tags(
    module: Optional[TagModule] = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await adopt_device_tags(db)
    rows = (await db.execute(text(_SELECT + (" WHERE t.module=:module" if module else "") + " ORDER BY LOWER(t.name), t.module"), {"module": module})).mappings().all()
    return [TagResponse(**r) for r in rows]


class CatalogTag(BaseModel):
    id: UUID
    name: str
    color: Optional[str]
    description: Optional[str]


class AssignedAsset(BaseModel):
    kind: str
    id: str
    name: str
    context: Optional[str]
    parent_id: Optional[str]


class AssetPage(BaseModel):
    items: list[AssignedAsset]
    more: bool


async def _check_catalog_read(db, user, module):
    manage = MODULE_PERMISSION[module]
    if not (await user_has_permission(db, user, manage.replace(".manage", ".view"))
            or await user_has_permission(db, user, manage)):
        raise HTTPException(403, "Permission to view this module is required")


@router.get("/catalog/{module}", response_model=list[CatalogTag])
async def module_catalog(module: TagModule, db: AsyncSession = Depends(get_db),
                         user: User = Depends(get_current_user)):
    await _check_catalog_read(db, user, module)
    await adopt_device_tags(db, only_module=module)
    return (await db.execute(text(
        "SELECT id, name, color, description FROM tags WHERE module=:module ORDER BY lower(name), id"
    ), {"module": module})).mappings().all()


# All expressions are server-owned. Interface visibility follows its parent device.
# IDs are row identities; parent_id is used to open the device's interfaces.
_ASSET_FIELDS = {
    "devices": ("Device", "a.hostname", "host(a.ip_address)", "NULL", ""),
    "device_interfaces": ("Interface", "coalesce(nullif(a.if_name,''), nullif(a.if_descr,''), 'Interface ' || a.if_index)",
                          "d.hostname || ' · ifIndex ' || a.if_index", "d.id::text", " JOIN devices d ON d.id=a.device_id"),
    "netpath_probes": ("NetPath probe", "a.name", "a.target_host", "NULL", ""),
    "servers": ("Server", "a.display_name", "a.hostname", "NULL", ""),
    "service_checks": ("Service check", "a.name", "a.check_type", "NULL", ""),
    "service_check_templates": ("Check template", "a.name", "a.check_type", "NULL", ""),
    "apm_services": ("APM service", "a.name", "a.team", "NULL", ""),
}


@router.get("/catalog/{module}/{tag_id}/assets", response_model=AssetPage)
async def assigned_assets(module: TagModule, tag_id: UUID, offset: int = Query(0, ge=0),
                          limit: int = Query(50, ge=1, le=100), db: AsyncSession = Depends(get_db),
                          user: User = Depends(get_current_user)):
    await _check_catalog_read(db, user, module)
    name = (await db.execute(text("SELECT name FROM tags WHERE id=:id AND module=:module"),
                             {"id": tag_id, "module": module})).scalar_one_or_none()
    if name is None:
        raise HTTPException(404, "Tag not found in this module")
    scope = await scoping.visible_tags(db, user)
    parts = []
    for table, col, storage in TAG_ARRAY_SURFACES:
        if MODULE_SURFACES[table] != module:
            continue
        if table == "netpath_probes" and not (await user_has_permission(db, user, "netpath.view")
                                              or await user_has_permission(db, user, "netpath.manage")):
            continue
        kind, label, context, parent, join = _ASSET_FIELDS[table]
        matches = scoping.jsonb_tags_visible if storage == "jsonb" else scoping.text_tags_visible
        where = matches(f"a.{col}", "tag_names")
        if scope is not None:
            visible = scoping.jsonb_tags_visible("d.tags") if table == "device_interfaces" else matches(f"a.{col}")
            where += f" AND {visible}"
        parts.append(f"SELECT '{kind}' AS kind, a.id::text AS id, {label} AS name, "
                     f"{context} AS context, {parent} AS parent_id FROM {table} a{join} WHERE {where}")
    query = "SELECT * FROM (" + " UNION ALL ".join(parts) + ") assets ORDER BY lower(name), kind, id LIMIT :limit OFFSET :offset"
    rows = (await db.execute(text(query), {"tag_names": [name.lower()], scoping.SCOPE_PARAM: scope,
                                          "limit": limit + 1, "offset": offset})).mappings().all()
    return AssetPage(items=[AssignedAsset(**row) for row in rows[:limit]], more=len(rows) > limit)


@router.post("", response_model=TagResponse, status_code=201)
async def create_tag(
    payload: TagCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _check_manage(db, user, payload.module)
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Tag name cannot be empty")
    dup = (await db.execute(
        text("SELECT 1 FROM tags WHERE module=:m AND LOWER(name) = LOWER(:n)"), {"n": name, "m": payload.module}
    )).first()
    if dup:
        raise HTTPException(status_code=409, detail=f"Tag '{name}' already exists")
    tag_id = (await db.execute(
        text("""INSERT INTO tags (name, color, description,module)
                VALUES (:n, :c, :d,:m) ON CONFLICT DO NOTHING RETURNING id"""),
        {"n": name, "c": payload.color or auto_color(name), "d": payload.description, "m": payload.module},
    )).scalar_one_or_none()
    if tag_id is None:
        raise HTTPException(409, "Tag already exists in this module")
    await db.commit()
    return await _tag_response(db, tag_id)


@router.patch("/{tag_id}", response_model=TagResponse)
async def update_tag(
    tag_id: UUID,
    payload: TagUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    cur = (await db.execute(
        text("SELECT name,module FROM tags WHERE id = :id FOR UPDATE"), {"id": tag_id}
    )).first()
    if not cur:
        raise HTTPException(status_code=404, detail="Tag not found")
    await _check_manage(db, user, cur.module)
    old_name = cur[0]

    new_name = old_name
    if payload.name is not None:
        new_name = payload.name.strip()
        if not new_name:
            raise HTTPException(status_code=422, detail="Tag name cannot be empty")
        clash = (await db.execute(
            text("SELECT 1 FROM tags WHERE LOWER(name) = LOWER(:n) AND module=:m AND id <> :id"),
            {"n": new_name, "id": tag_id,"m": cur.module},
        )).first()
        if clash:
            raise HTTPException(status_code=409, detail=f"Tag '{new_name}' already exists")

    fields: dict = {"name": new_name}
    if payload.color is not None:
        fields["color"] = payload.color
    if payload.description is not None:
        fields["description"] = payload.description
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    await db.execute(
        text(f"UPDATE tags SET {sets}, updated_at = NOW() WHERE id = :id"),
        {**fields, "id": tag_id},
    )

    if new_name != old_name:
        # The registry is authoritative: a rename follows the tag everywhere it
        # is used — every tagged surface and every tag-scoped rule or window.
        await _check_references(db, old_name, new_name)
        await _change_assignments(db, cur.module, old_name, new_name)

    await db.commit()
    return await _tag_response(db, tag_id)


@router.delete("/{tag_id}", status_code=204)
async def delete_tag(
    tag_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    cur = (await db.execute(
        text("SELECT name,module FROM tags WHERE id = :id FOR UPDATE"), {"id": tag_id}
    )).first()
    if not cur:
        raise HTTPException(status_code=404, detail="Tag not found")
    name = cur[0]

    await _check_manage(db, user, cur.module)
    await _check_references(db, name)
    await _change_assignments(db, cur.module, name)
    await db.execute(text("DELETE FROM tags WHERE id = :id"), {"id": tag_id})
    await db.commit()
