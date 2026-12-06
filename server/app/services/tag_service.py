"""Tag registry helpers.

Tags live in two places by design: the `tags` table is the catalog (stable
id, canonical spelling, color, description) while assignments stay in the
devices.tags JSONB array, so jsonb_exists() filters, maintenance-window tag
scoping and the GIN index keep working unchanged.

Every device write goes through canonicalize_tags() so a device row only
ever carries registry spellings ("Core" and "core" can't drift apart) and
labels the registry has never seen auto-register instead of erroring —
CSV imports and raw API clients keep working with zero ceremony.
"""

from typing import Literal
import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Kept in sync with the seed palette in migrate-067-tag-registry.sql.
PALETTE = [
    "#6366f1", "#0ea5e9", "#10b981", "#f59e0b", "#ef4444",
    "#8b5cf6", "#ec4899", "#14b8a6", "#f97316", "#84cc16",
]

MAX_TAG_LEN = 64

# Every surface that stores tag assignments as an array, and every column
# that stores a single tag name as a scope. Declared once so a rename or
# delete cannot silently miss one — see the note in api/v1/tags.py.
#
# (table, column, kind) — kind is the storage shape: "jsonb" for JSONB text
# arrays, "text[]" for Postgres TEXT[]. service_checks and friends predate
# the registry with TEXT[]; converting them would touch the ORM model and
# every reader for no behavioral gain, so propagation speaks both shapes.
TAG_ARRAY_SURFACES: tuple[tuple[str, str, str], ...] = (
    ("devices", "tags", "jsonb"),
    ("servers", "tags", "jsonb"),
    ("device_interfaces", "tags", "jsonb"),
    ("apm_services", "tags", "jsonb"),
    ("service_checks", "tags", "text[]"),
    ("service_check_templates", "tags", "text[]"),
    ("netpath_probes", "tags", "text[]"),
)

# users.scope_tags and roles.scope_tags participate in RENAME only: access must
# follow a renamed tag, but a DELETE keeps the (now matching-nothing) name in
# the scope — stripping it could silently widen a user (or every member of a
# role) whose last scope tag was deleted to an unrestricted view. Fail-closed.
# See migrate-104 and migrate-154.
TAG_RENAME_ONLY_SURFACES: tuple[tuple[str, str, str], ...] = (
    ("users", "scope_tags", "jsonb"),
    ("roles", "scope_tags", "jsonb"),
)

TAG_SCOPE_COLUMNS: tuple[tuple[str, str, str | None], ...] = (
    ("device_maintenance", "scope_tag", "scope_type IN ('tag', 'server_tag')"),
    ("service_check_maintenance", "scope_tag", "scope_type = 'tag'"),
    ("alert_rules", "scope_tag", None),
)


TagModule = Literal["network", "servers", "services", "apm"]
MODULE_PERMISSION = {"network": "devices.manage", "servers": "servers.manage",
                     "services": "service_checks.manage", "apm": "apm.manage"}
MODULE_SURFACES = {"devices": "network", "device_interfaces": "network", "netpath_probes": "network",
                   "servers": "servers", "apm_services": "apm", "service_checks": "services",
                   "service_check_templates": "services"}


def auto_color(name: str) -> str:
    """Deterministic palette pick so a tag gets the same color everywhere."""
    return PALETTE[sum(name.lower().encode()) % len(PALETTE)]


def clean_tags(raw) -> list[str]:
    """Trim, drop empties, cap length, dedupe case-insensitively.

    First spelling wins and input order is preserved.
    """
    out: list[str] = []
    seen: set[str] = set()
    for t in raw or []:
        t = str(t).strip()[:MAX_TAG_LEN]
        if not t or t.lower() in seen:
            continue
        seen.add(t.lower())
        out.append(t)
    return out


def tag_set(raw) -> set[str]:
    """Lowercased tag names from a devices.tags JSONB value, for scope matching.

    Callers read the column straight out of raw SQL, where it can arrive as a
    decoded list, as NULL for a device that has never been tagged, or as a JSON
    string depending on the driver. Comparison is case-insensitive because the
    registry canonicalises spelling but assignments written before it existed
    may not match its casing.
    """
    if not raw:
        return set()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return set()
    if not isinstance(raw, (list, tuple, set)):
        return set()
    # `if t` first: a None element would otherwise stringify to the literal
    # tag "none" and match a rule scoped to a tag of that name.
    return {str(t).strip().lower() for t in raw if t and str(t).strip()}


async def canonicalize_tags(db: AsyncSession, raw, module: str = "network") -> list[str]:
    """Assign canonical names within one module, preserving concurrent first writes."""
    out = []
    for name in clean_tags(raw):
        params = {"module": module, "name": name, "color": auto_color(name)}
        lookup = text("SELECT name FROM tags WHERE module=:module AND lower(name)=lower(:name)")
        canonical = (await db.execute(lookup, params)).scalar()
        if canonical is None:
            await db.execute(text("INSERT INTO tags(module,name,color) VALUES (:module,:name,:color) "
                                  "ON CONFLICT DO NOTHING"), params)
            canonical = (await db.execute(lookup, params)).scalar_one()
        out.append(canonical)
    return out


async def adopt_device_tags(db: AsyncSession, commit: bool = True, *, only_module: TagModule | None = None) -> int:
    """Adopt assignments from imports that wrote the inventory directly."""
    missing = []
    for tbl, col, kind in TAG_ARRAY_SURFACES:
        module = MODULE_SURFACES[tbl]
        if only_module is not None and module != only_module:
            continue
        elements = f"jsonb_array_elements_text(t.{col})" if kind == "jsonb" else f"unnest(t.{col})"
        missing.append(f"SELECT DISTINCT '{module}' AS module, btrim(el) AS name FROM {tbl} t, {elements} el "
                       f"WHERE btrim(el) <> '' AND NOT EXISTS (SELECT 1 FROM tags x WHERE "
                       f"x.module='{module}' AND lower(x.name)=lower(btrim(el)))")
    rows = (await db.execute(text(" UNION ".join(missing)))).all()
    for module, name in rows:
        await canonicalize_tags(db, [name], module)
    if rows and commit:
        await db.commit()
    return len(rows)
