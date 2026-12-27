from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, TypedDict

# =====================================================================
# 1. RECORD SCHEMAS & TOP-LEVEL STATE SHAPE
# TypedDict gives editors and type checkers exact field names and types,
# while remaining a normal Python dict at runtime.
# =====================================================================

class UserRecord(TypedDict):
    id: str
    email: str
    display_name: str
    dietary_prefs: list[str]
    expiry_warn_days: int
    created_at: str


class PantryItemRecord(TypedDict):
    id: str
    user_id: str
    barcode: str | None
    name: str
    category: str
    quantity: float
    unit: str
    location: str
    expires_at: date | None
    created_at: str


class InventoryHistoryEvent(TypedDict):
    id: str
    user_id: str
    item_id: str
    delta_qty: float
    reason: str
    created_at: str


class GroceryItemRecord(TypedDict):
    id: str
    user_id: str
    item_id: str | None
    name: str
    quantity: float
    unit: str
    checked: bool
    source: str


class RecipeRecord(TypedDict):
    id: str
    user_id: str
    title: str
    ingredients_summary: str
    steps_summary: str
    created_at: str


class RecipeHistoryEvent(TypedDict):
    id: str
    user_id: str
    recipe_id: str
    cooked_at: str
    used_item_ids: list[str]


class PantryState(TypedDict):
    # ID-keyed maps give fast O(1) lookup by ID
    users: dict[str, UserRecord]
    pantry_items: dict[str, PantryItemRecord]
    grocery_items: dict[str, GroceryItemRecord]
    recipes: dict[str, RecipeRecord]
    # Append-only lists keep chronological event logs without overwriting history
    inventory_history: list[InventoryHistoryEvent]
    recipe_history: list[RecipeHistoryEvent]


# Allowed enum-like values for domain guardrails
_VALID_LOCATIONS = {"fridge", "pantry", "freezer"}
_VALID_REASONS = {"added", "cooked", "expired", "adjusted"}
_VALID_SOURCES = {"manual", "recipe", "low_stock"}


# =====================================================================
# 2. INTERNAL HELPERS (DATES, TEXT NORMALIZATION, EXISTENCE CHECKS)
# =====================================================================


def _now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def _parse_date(value: date | str | None) -> date | None:
    """Convert None, a date object, or an ISO YYYY-MM-DD string into a date."""
    if value is None:
        return None
    # Check `not isinstance(value, datetime)` because datetime is a subclass of date
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    raise ValueError(f"Invalid date value: {value!r}")


def _normalize_name(name: str) -> str:
    """Trim outer spaces, collapse repeated inner spaces, and lowercase for matching."""
    return " ".join(name.strip().lower().split())


def _require_user(state: PantryState, user_id: str) -> UserRecord:
    """Look up a user by ID or raise KeyError if they do not exist."""
    if user_id not in state["users"]:
        raise KeyError(f"Unknown user_id: {user_id}")
    return state["users"][user_id]


def _require_pantry_item(state: PantryState, item_id: str) -> PantryItemRecord:
    """Look up a pantry item by ID or raise KeyError if it does not exist."""
    if item_id not in state["pantry_items"]:
        raise KeyError(f"Unknown item_id: {item_id}")
    return state["pantry_items"][item_id]


def _require_recipe(state: PantryState, recipe_id: str) -> RecipeRecord:
    """Look up a recipe by ID or raise KeyError if it does not exist."""
    if recipe_id not in state["recipes"]:
        raise KeyError(f"Unknown recipe_id: {recipe_id}")
    return state["recipes"][recipe_id]


def _append_inventory_event(
    state: PantryState,
    *,
    event_id: str,
    user_id: str,
    item_id: str,
    delta_qty: float,
    reason: str,
    created_at: str | None = None,
) -> InventoryHistoryEvent:
    """Validate reason and append a stock-change record to inventory_history."""
    if reason not in _VALID_REASONS:
        raise ValueError(f"Invalid inventory reason: {reason}")
    event: InventoryHistoryEvent = {
        "id": event_id,
        "user_id": user_id,
        "item_id": item_id,
        "delta_qty": delta_qty,
        "reason": reason,
        "created_at": created_at or _now_iso(),
    }
    state["inventory_history"].append(event)
    return event


# =====================================================================
# 3. STATE INITIALIZER & USER MANAGEMENT
# =====================================================================


def create_state() -> PantryState:
    """Return a fresh state dict with empty collections so calls never share state."""
    return {
        "users": {},
        "pantry_items": {},
        "grocery_items": {},
        "recipes": {},
        "inventory_history": [],
        "recipe_history": [],
    }


def create_user(
    state: PantryState,
    user_id: str,
    email: str,
    display_name: str,
    dietary_prefs: list[str] | None = None,
    expiry_warn_days: int = 3,
) -> UserRecord:
    """Create and store a new user record after checking warning-day bounds."""
    if expiry_warn_days < 0:
        raise ValueError("expiry_warn_days cannot be negative")

    # Copy `dietary_prefs` into a new list so caller edits do not mutate stored state
    user: UserRecord = {
        "id": user_id,
        "email": email,
        "display_name": display_name,
        "dietary_prefs": list(dietary_prefs) if dietary_prefs is not None else [],
        "expiry_warn_days": expiry_warn_days,
        "created_at": _now_iso(),
    }
    state["users"][user_id] = user
    return user


def delete_user(state: PantryState, user_id: str) -> None:
    """Remove a user and cascade-delete all records and history tied to that user."""
    _require_user(state, user_id)
    del state["users"][user_id]

    # Filter out records owned by `user_id` across every collection to avoid orphans
    state["pantry_items"] = {
        k: v for k, v in state["pantry_items"].items() if v["user_id"] != user_id
    }
    state["grocery_items"] = {
        k: v for k, v in state["grocery_items"].items() if v["user_id"] != user_id
    }
    state["recipes"] = {
        k: v for k, v in state["recipes"].items() if v["user_id"] != user_id
    }
    state["inventory_history"] = [
        ev for ev in state["inventory_history"] if ev["user_id"] != user_id
    ]
    state["recipe_history"] = [
        ev for ev in state["recipe_history"] if ev["user_id"] != user_id
    ]


# =====================================================================
# 4. PANTRY STOCK & EXPIRY QUERIES
# =====================================================================


def add_pantry_item(
    state: PantryState,
    item_id: str,
    user_id: str,
    name: str,
    category: str,
    quantity: float,
    unit: str,
    location: str,
    expires_at: date | str | None = None,
    barcode: str | None = None,
) -> PantryItemRecord:
    """Add a new pantry item with positive initial quantity and log an 'added' event."""
    _require_user(state, user_id)
    if quantity <= 0:
        raise ValueError("Initial quantity must be greater than 0")
    if location not in _VALID_LOCATIONS:
        raise ValueError(f"Invalid location: {location}")

    parsed_expiry = _parse_date(expires_at)
    now_str = _now_iso()
    item: PantryItemRecord = {
        "id": item_id,
        "user_id": user_id,
        "barcode": barcode,
        "name": name,
        "category": category,
        "quantity": quantity,
        "unit": unit,
        "location": location,
        "expires_at": parsed_expiry,
        "created_at": now_str,
    }
    state["pantry_items"][item_id] = item

    # Record initial stock entry in the append-only inventory ledger
    _append_inventory_event(
        state,
        event_id=f"inv_{len(state['inventory_history']) + 1}_{item_id}",
        user_id=user_id,
        item_id=item_id,
        delta_qty=quantity,
        reason="added",
        created_at=now_str,
    )
    return item


def adjust_quantity(
    state: PantryState,
    item_id: str,
    delta_qty: float,
    reason: str,
    created_at: str | None = None,
) -> PantryItemRecord:
    """Change a pantry item's quantity by delta_qty and append an inventory event."""
    item = _require_pantry_item(state, item_id)
    if delta_qty == 0:
        raise ValueError("delta_qty cannot be zero")
    if reason not in _VALID_REASONS:
        raise ValueError(f"Invalid reason: {reason}")

    # Validate before mutating so failed calls never leave partial state changes
    new_qty = item["quantity"] + delta_qty
    if new_qty < 0:
        raise ValueError("Resulting quantity cannot be negative")

    item["quantity"] = new_qty
    _append_inventory_event(
        state,
        event_id=f"inv_{len(state['inventory_history']) + 1}_{item_id}",
        user_id=item["user_id"],
        item_id=item_id,
        delta_qty=delta_qty,
        reason=reason,
        created_at=created_at,
    )
    return item


def list_expiring_items(
    state: PantryState,
    user_id: str,
    as_of: date | str | None = None,
) -> list[PantryItemRecord]:
    """Return a user's pantry items expiring on or before as_of + expiry_warn_days."""
    user = _require_user(state, user_id)
    ref_date = _parse_date(as_of) or date.today()
    warn_days = user["expiry_warn_days"]

    expiring: list[PantryItemRecord] = []
    for item in state["pantry_items"].values():
        if item["user_id"] != user_id:
            continue
        expiry = _parse_date(item["expires_at"])
        if expiry is None:
            continue
        # Negative days means already expired; both expired and near-expiry match
        days_until_expiry = (expiry - ref_date).days
        if days_until_expiry <= warn_days:
            expiring.append(item)
    return expiring


# =====================================================================
# 5. GROCERY LIST & PANTRY TRANSFER
# =====================================================================


def add_grocery_item(
    state: PantryState,
    grocery_id: str,
    user_id: str,
    name: str,
    quantity: float,
    unit: str,
    source: str = "manual",
    item_id: str | None = None,
) -> GroceryItemRecord:
    """Add a grocery item or merge into an existing unchecked match for the same user."""
    _require_user(state, user_id)
    if quantity <= 0:
        raise ValueError("Grocery quantity must be greater than 0")
    if source not in _VALID_SOURCES:
        raise ValueError(f"Invalid grocery source: {source}")

    # Deduplicate against unchecked items with the same normalized name and unit
    target_norm = _normalize_name(name)
    for existing in state["grocery_items"].values():
        if (
            existing["user_id"] == user_id
            and not existing["checked"]
            and _normalize_name(existing["name"]) == target_norm
            and existing["unit"] == unit
        ):
            existing["quantity"] += quantity
            if item_id is not None and existing["item_id"] is None:
                existing["item_id"] = item_id
            return existing

    record: GroceryItemRecord = {
        "id": grocery_id,
        "user_id": user_id,
        "item_id": item_id,
        "name": name,
        "quantity": quantity,
        "unit": unit,
        "checked": False,
        "source": source,
    }
    state["grocery_items"][grocery_id] = record
    return record


def move_grocery_to_pantry(
    state: PantryState,
    grocery_id: str,
    item_id: str,
    location: str,
    expires_at: date | str | None = None,
) -> PantryItemRecord:
    """Move a grocery item into pantry stock (updating or creating) and remove it."""
    if grocery_id not in state["grocery_items"]:
        raise KeyError(f"Unknown grocery_id: {grocery_id}")
    if location not in _VALID_LOCATIONS:
        raise ValueError(f"Invalid location: {location}")

    grocery = state["grocery_items"][grocery_id]
    user_id = grocery["user_id"]
    _require_user(state, user_id)

    parsed_expiry = _parse_date(expires_at)

    # Top up an existing pantry item or create a new one, logging inventory history
    if item_id in state["pantry_items"]:
        item = adjust_quantity(
            state,
            item_id=item_id,
            delta_qty=grocery["quantity"],
            reason="added",
        )
        item["location"] = location
        if parsed_expiry is not None:
            item["expires_at"] = parsed_expiry
    else:
        item = add_pantry_item(
            state=state,
            item_id=item_id,
            user_id=user_id,
            name=grocery["name"],
            category=grocery["source"],
            quantity=grocery["quantity"],
            unit=grocery["unit"],
            location=location,
            expires_at=parsed_expiry,
            barcode=None,
        )

    del state["grocery_items"][grocery_id]
    return item


# =====================================================================
# 6. RECIPES & COOKING LEDGER
# =====================================================================


def save_recipe(
    state: PantryState,
    recipe_id: str,
    user_id: str,
    title: str,
    ingredients_summary: str,
    steps_summary: str,
) -> RecipeRecord:
    """Save a new recipe record for an existing user."""
    _require_user(state, user_id)
    recipe: RecipeRecord = {
        "id": recipe_id,
        "user_id": user_id,
        "title": title,
        "ingredients_summary": ingredients_summary,
        "steps_summary": steps_summary,
        "created_at": _now_iso(),
    }
    state["recipes"][recipe_id] = recipe
    return recipe


def record_cooked_recipe(
    state: PantryState,
    history_id: str,
    user_id: str,
    recipe_id: str,
    used_items_and_deltas: list[tuple[str, float]] | list[dict[str, Any]],
    cooked_at: str | None = None,
) -> RecipeHistoryEvent:
    """Validate all used items first, deduct stock, and record a cooked-recipe event."""
    _require_user(state, user_id)
    _require_recipe(state, recipe_id)

    # Pass 1: validate every item, ownership, sign, and balance before any mutation
    normalized_usages: list[tuple[str, float]] = []
    for entry in used_items_and_deltas:
        if isinstance(entry, dict):
            uid = entry["item_id"]
            delta = float(entry["delta_qty"])
        else:
            uid, delta = entry
            delta = float(delta)

        item = _require_pantry_item(state, uid)
        if item["user_id"] != user_id:
            raise ValueError(f"Item {uid} does not belong to user {user_id}")
        if delta >= 0:
            raise ValueError("Cooked item delta_qty must be negative")
        if item["quantity"] + delta < 0:
            raise ValueError(f"Insufficient quantity for item {uid}")
        normalized_usages.append((uid, delta))

    timestamp = cooked_at or _now_iso()
    used_item_ids: list[str] = []

    # Pass 2: deduct quantities (each call also logs a 'cooked' inventory event)
    for uid, delta in normalized_usages:
        adjust_quantity(
            state=state,
            item_id=uid,
            delta_qty=delta,
            reason="cooked",
            created_at=timestamp,
        )
        used_item_ids.append(uid)

    event: RecipeHistoryEvent = {
        "id": history_id,
        "user_id": user_id,
        "recipe_id": recipe_id,
        "cooked_at": timestamp,
        "used_item_ids": used_item_ids,
    }
    state["recipe_history"].append(event)
    return event