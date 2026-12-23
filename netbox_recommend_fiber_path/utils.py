"""
Fiber Path Finding Algorithms and Cable Management Utilities

This module contains the core business logic for the NetBox Recommended Fiber Path plugin.
It implements sophisticated pathfinding algorithms optimized for fiber optic infrastructure
and provides utilities for managing NetBox cable records.

Key Algorithms:
- Breadth-First Search (BFS) for shortest path discovery
- Device connectivity graph construction  
- Port-level path assembly with position matching
- Dual path finding for redundancy
- Cable creation and termination management

The algorithms are designed to work with NetBox's Device, Cable, FrontPort, and RearPort
models while respecting location constraints and fiber type requirements.

Author: NetBox Fiber Path Plugin Team
License: MIT
"""

from dcim.models import Device, FrontPort, RearPort, Cable, CableTermination, Interface
from collections import deque, defaultdict
from django.db import transaction
from django.db.models import Q
from django.contrib.contenttypes.models import ContentType
import re
import uuid
import logging
import xml.etree.ElementTree as ET
import svgwrite

# NetBox 4.5+ replaces FrontPort.rear_port / rear_port_position with PortMapping model
try:
    from dcim.models import PortMapping
    HAS_PORT_MAPPING = True
except ImportError:
    HAS_PORT_MAPPING = False

logger = logging.getLogger(__name__)


def get_front_port_rear_mapping(front_port):
    """
    Return ``(rear_port_id, rear_port_position)`` for a FrontPort, compatible
    with both NetBox <=4.4 (direct fields) and >=4.5 (PortMapping model).
    """
    rp_id = getattr(front_port, "rear_port_id", None)
    pos = getattr(front_port, "rear_port_position", None)
    if rp_id is not None and pos is not None:
        return rp_id, pos

    if HAS_PORT_MAPPING:
        # Use .all() to read from the prefetch cache (prefetch_related("mappings")).
        # .order_by(...).first() creates a new queryset and bypasses the prefetch
        # cache, firing a fresh DB query on every call.
        mappings = list(front_port.mappings.all())
        if mappings:
            mapping = min(mappings, key=lambda m: m.front_port_position)
            return mapping.rear_port_id, mapping.rear_port_position

    return rp_id, pos


def get_rear_port_position(front_port):
    """
    Return the rear_port_position for a FrontPort, compatible with both
    NetBox <=4.4 (direct field) and >=4.5 (PortMapping model).
    """
    _, pos = get_front_port_rear_mapping(front_port)
    return pos


def fiber_type_q(field, fiber_type):
    """
    Build a Q object that matches a cable type field against a base fiber type
    AND all its NetBox sub-types (e.g. ``smf`` matches ``smf``, ``smf-os2``, etc.).

    Uses ``__startswith`` so that any future sub-types added to NetBox are
    automatically picked up without code changes.

    Args:
        field (str): ORM field path, e.g. ``"frontports__cable__type"`` or ``"cable__type"``.
        fiber_type (str): Base fiber type – ``"smf"`` or ``"mmf"``.

    Returns:
        Q: A Django Q object suitable for ``.filter()``.

    Example::

        Device.objects.filter(
            fiber_type_q("frontports__cable__type", "smf") |
            fiber_type_q("rearports__cable__type", "smf"),
            role__slug="odf",
        )
    """
    return Q(**{field: fiber_type}) | Q(**{f"{field}__startswith": f"{fiber_type}-"})


def matches_fiber_type(cable_type, required_fiber_type):
    """
    Check whether a cable's type string matches a required base fiber type,
    including sub-types.

    Examples::

        matches_fiber_type("smf",     "smf")  # True
        matches_fiber_type("smf-os2", "smf")  # True
        matches_fiber_type("mmf-om3", "mmf")  # True
        matches_fiber_type("mmf-om4", "smf")  # False
        matches_fiber_type("",        "smf")  # False
        matches_fiber_type(None,      "smf")  # False
    """
    if not cable_type:
        return False
    return cable_type == required_fiber_type or cable_type.startswith(f"{required_fiber_type}-")


# All recognized fiber sub-types (used for ``__in`` filters where ``startswith``
# is not available, e.g. widget option queries).
ALL_FIBER_TYPES = ["smf", "smf-os2", "mmf", "mmf-om1", "mmf-om2", "mmf-om3", "mmf-om4", "mmf-om5"]

# Default hybrid ODF port labels (overridable via PLUGINS_CONFIG['netbox_recommend_fiber_path']['hybrid_port_labels'])
_DEFAULT_HYBRID_PORT_LABELS = {
    "smf": ["Singlemode", "Singelmode"],
    "mmf": ["Multimode"],
}


def get_hybrid_port_labels():
    """
    Return configured ``{fiber_type: [label, ...]}`` for hybrid ODF FrontPorts.

    Reads ``PLUGINS_CONFIG['netbox_recommend_fiber_path']['hybrid_port_labels']``
    when available, falling back to ``_DEFAULT_HYBRID_PORT_LABELS``.
    """
    configured = None
    try:
        from django.conf import settings
        plugins_cfg = getattr(settings, "PLUGINS_CONFIG", None) or {}
        plugin_cfg = plugins_cfg.get("netbox_recommend_fiber_path") or {}
        configured = plugin_cfg.get("hybrid_port_labels")
    except Exception:
        configured = None

    source = configured if isinstance(configured, dict) else _DEFAULT_HYBRID_PORT_LABELS
    result = {}
    for base_type in ("smf", "mmf"):
        raw = source.get(base_type, _DEFAULT_HYBRID_PORT_LABELS[base_type])
        if isinstance(raw, str):
            raw = [raw]
        result[base_type] = [str(lbl).strip() for lbl in (raw or []) if str(lbl).strip()]
    return result


def get_hybrid_label_map():
    """Return ``{lowercase_label: base_fiber_type}`` from configured hybrid labels."""
    label_map = {}
    for base_type, labels in get_hybrid_port_labels().items():
        for lbl in labels:
            label_map[lbl.lower()] = base_type
    return label_map


def hybrid_label_q(field, fiber_type=None):
    """
    Build a case-insensitive ``Q`` filter matching configured hybrid FrontPort
    labels for ``fiber_type`` (or all fiber types if ``fiber_type`` is None).
    """
    labels_by_type = get_hybrid_port_labels()
    if fiber_type:
        labels = labels_by_type.get(fiber_type, [])
    else:
        labels = [lbl for lbls in labels_by_type.values() for lbl in lbls]
    if not labels:
        return Q(pk__in=[])
    q = Q()
    for lbl in labels:
        q |= Q(**{f"{field}__iexact": lbl})
    return q


def _natural_port_sort_key(port):
    """
    Sort port names naturally so '2' comes before '10' and 'FP-2' before 'FP-10'.
    """
    name = str(getattr(port, "name", "") or "")
    tokens = [
        (0, int(part)) if part.isdigit() else (1, part.lower())
        for part in re.split(r"(\d+)", name)
        if part
    ]
    return (tokens, getattr(port, "id", 0) or 0)


def is_port_fiber_type_compatible(fp, fiber_type):
    """
    Return True if a FrontPort is compatible with the requested ``fiber_type``.

    Rules (in priority order):
    1. If the port has a cable with a typed ``cable.type`` → use
       ``matches_fiber_type`` (handles sub-types like smf-os2).
    2. If the port has NO cable (free port) and a non-empty ``label`` →
       check ``get_hybrid_label_map()`` (configurable via ``PLUGINS_CONFIG``).
       This covers hybrid ODFs where individual ports are labeled by fiber type.
    3. Otherwise (no cable, no label) → accept the port for any fiber type
       (normal homogeneous ODF).
    """
    if fp.cable is not None:
        # Port is occupied; its cable type identifies the fiber
        return matches_fiber_type(fp.cable.type, fiber_type)
    # Free port — check label for hybrid ODFs
    label = (fp.label or "").strip().lower()
    if label:
        port_base_type = get_hybrid_label_map().get(label)
        if port_base_type is not None:
            return port_base_type == fiber_type
        # Unknown label — be permissive
    return True  # Normal unlabeled free port: compatible with any fiber type


def get_duplex_partner_port(fp, strand_count=2, ordered_ports=None):
    """
    Return the duplex partner FrontPort for ``fp`` (the next FrontPort on the
    same device in natural port order), or ``None`` if strand_count < 2 or no
    partner exists.

    This is the same pairing logic used by ``generate_fiber_path_svg``,
    pathfinding, and cable saving so all layers agree on which two ports form
    a duplex pair.
    """
    if not fp or strand_count < 2:
        return None
    try:
        if ordered_ports is None:
            device_fps = sorted(
                FrontPort.objects.filter(device=fp.device),
                key=_natural_port_sort_key,
            )
        else:
            device_fps = ordered_ports
        for i, p in enumerate(device_fps):
            if p.id == fp.id and i + 1 < len(device_fps):
                return device_fps[i + 1]
    except Exception:  # noqa: BLE001
        pass
    return None


def build_path_display(path, strand_count=2):
    """
    Given a list of FrontPort objects (the BFS-returned single-strand path)
    and the chosen ``strand_count``, return a list of dicts suitable for
    template rendering::

        [{"port": <FrontPort>, "partner_name": "2" | None, "ports_label": "1, 2"}, ...]

    For simplex (strand_count=1) ``partner_name`` is ``None`` and
    ``ports_label`` is just the single port name. For duplex it is
    ``"<fp.name>, <partner.name>"``. Skips partner lookup entirely for
    simplex so we don't pay the per-hop FrontPort query.
    """
    display = []
    if not path:
        return display
    ordered_by_device = {}
    if strand_count >= 2:
        device_ids = {fp.device_id for fp in path if getattr(fp, "device_id", None) is not None}
        if device_ids:
            by_dev = defaultdict(list)
            for p in FrontPort.objects.filter(device_id__in=device_ids):
                by_dev[p.device_id].append(p)
            for dev_id, fps in by_dev.items():
                ordered_by_device[dev_id] = sorted(fps, key=_natural_port_sort_key)

    for fp in path:
        if strand_count >= 2:
            partner = get_duplex_partner_port(
                fp, strand_count, ordered_ports=ordered_by_device.get(getattr(fp, "device_id", None))
            )
        else:
            partner = None
        partner_name = partner.name if partner else None
        ports_label = f"{fp.name}, {partner_name}" if partner_name else fp.name
        display.append({"port": fp, "partner_name": partner_name, "ports_label": ports_label})
    return display


def are_odfs_connectable(device_a, device_b):
    """
    Determine if two ODF devices can be connected for fiber path planning.

    This function uses a multi-layered approach to determine if ODFs can be interconnected:
    1. Same device (always connectable)
    2. Same rack connectivity for physical proximity
    3. Same room connectivity (using rack custom field)
    4. Tag-based connectivity for explicit control
    5. Rear port connections (handled separately with position matching)

    Connection Logic:
    1. **Same device**: A device is always connectable to itself
    2. **Same rack**: ODFs in the same rack are considered connectable (flexible)
    3. **Same room**: ODFs with racks in the same room number are connectable (flexible)
    4. **Tag-based**: ODFs with matching tags are considered connectable
    5. **No connection**: ODFs without any of the above relationships are NOT connectable

    Args:
        device_a (Device): First ODF device to compare
        device_b (Device): Second ODF device to compare

    Returns:
        bool: True if ODFs are considered connectable, False otherwise

    Examples:
        - Same rack: odf-1 [rack-01] and odf-2 [rack-01] → True
        - Same room: odf-1 [room=R101] and odf-2 [room=R101] → True
        - Tagged ODFs: odf-1 [fiber-backbone] and odf-2 [fiber-backbone] → True
        - No relationship: odf-1 [room=R101] and odf-2 [room=R102] → False

    Tag Usage:
        Use tags like 'fiber-backbone', 'building-interconnect', 'floor-distribution',
        or site-specific identifiers to define connectivity groups.
        
    Room Number Usage:
        Set 'rack_room_number' custom field on racks to group them by physical room.
        Examples: 'R101', 'DC1-ROOM-A', 'Floor3-E', etc.
    """
    if not device_a or not device_b:
        return False

    # Same device
    if device_a.id == device_b.id:
        return True

    # Check for same rack connectivity (highest priority for physical proximity)
    if device_a.rack and device_b.rack and device_a.rack.id == device_b.rack.id:
        logger.debug(f"ODFs connectable via same rack: {device_a.name} and {device_b.name} in rack {device_a.rack.name}")
        return True

    # Check for same room connectivity (using rack custom field)
    def get_rack_room_number(device):
        """Extract room number from rack's custom_field_data"""
        if device.rack and hasattr(device.rack, 'custom_field_data') and device.rack.custom_field_data:
            return device.rack.custom_field_data.get('rack_room_number')
        return None
    
    room_a = get_rack_room_number(device_a)
    room_b = get_rack_room_number(device_b)
    if room_a and room_b and room_a == room_b:
        logger.debug(f"ODFs connectable via same room: {device_a.name} and {device_b.name} in room {room_a}")
        return True

    # Get device tags - tags are accessed via device.tags.all()
    tags_a = set(tag.name for tag in device_a.tags.all())
    tags_b = set(tag.name for tag in device_b.tags.all())

    # Check for matching tags that indicate connectivity
    if tags_a and tags_b:
        matching_tags = tags_a.intersection(tags_b)
        if matching_tags:
            logger.debug(f"ODFs connectable via matching tags: {matching_tags}")
            return True

    # If no connectivity relationship exists, ODFs are not connectable
    # Note: This is intentionally not logged because it fires O(n²) for every ODF pair
    return False


def find_nearby_odfs(device, fiber_type=None):
    """
    Find ODF devices that are near a given device (typically a switch).

    Uses the same connectivity checks as are_odfs_connectable():
    1. Same rack — ODFs in the same rack as the device
    2. Same room — ODFs whose rack has the same rack_room_number custom field
    3. Matching tags — ODFs that share at least one tag with the device

    Args:
        device (Device): The device to find nearby ODFs for (e.g. a switch).
        fiber_type (str, optional): If given, only return ODFs that have cables
            matching this fiber type (e.g. 'smf', 'mmf').

    Returns:
        list[Device]: Nearby ODF devices, ordered by proximity
            (same rack first, then same room, then tags).
    """
    base_qs = Device.objects.filter(role__slug="odf").select_related(
        "site", "location", "rack"
    ).prefetch_related("tags")

    # NOTE: We intentionally do NOT filter by fiber_type here.
    # The nearby-ODF search finds physically close ODFs; the BFS pathfinding
    # algorithm will verify fiber type compatibility along the actual path.
    # Filtering here would exclude ODFs that have free ports (no cables yet)
    # or ODFs whose existing cables happen to be a different type.

    # Restrict to same site as the device (or same site as its rack/location,
    # since a device's site may differ from the site where its rack lives).
    site_ids = set()
    if device.site_id:
        site_ids.add(device.site_id)
    if device.rack and device.rack.site_id:
        site_ids.add(device.rack.site_id)
    if device.location and device.location.site_id:
        site_ids.add(device.location.site_id)
    if site_ids:
        base_qs = base_qs.filter(site_id__in=site_ids)

    candidates = list(base_qs)

    # Debug: check if any candidate shares the device's rack
    if device.rack_id:
        rack_candidates = [c for c in candidates if c.rack_id == device.rack_id]
        logger.debug(
            f"find_nearby_odfs({device.name}): {len(candidates)} total ODF candidates at site, "
            f"{len(rack_candidates)} in rack_id={device.rack_id} ({device.rack}): "
            f"{[c.name for c in rack_candidates]}"
        )

    same_rack = []
    same_room = []
    tag_match = []

    device_tags = set(tag.name for tag in device.tags.all())

    # Debug: log the device's rack/location/room info
    logger.debug(
        f"find_nearby_odfs({device.name}): rack={device.rack} (id={device.rack_id}), "
        f"location={device.location} (id={device.location_id}), "
        f"site={device.site} (id={device.site_id}), site_name='{device.site.name if device.site else None}', "
        f"tags={device_tags}"
    )

    def _get_rack_room(dev):
        if dev.rack and hasattr(dev.rack, "custom_field_data") and dev.rack.custom_field_data:
            return dev.rack.custom_field_data.get("rack_room_number")
        return None

    device_room = _get_rack_room(device)

    for odf in candidates:
        if odf.id == device.id:
            continue

        # Priority 1: same rack
        if device.rack_id and odf.rack_id and device.rack_id == odf.rack_id:
            same_rack.append(odf)
            continue

        # Priority 2: same room
        odf_room = _get_rack_room(odf)
        if device_room and odf_room and device_room == odf_room:
            same_room.append(odf)
            continue

        # Priority 3: matching tags
        if device_tags:
            odf_tags = set(tag.name for tag in odf.tags.all())
            if device_tags.intersection(odf_tags):
                tag_match.append(odf)
                continue

    result = same_rack + same_room + tag_match
    logger.debug(
        f"find_nearby_odfs({device.name}): {len(same_rack)} same-rack, "
        f"{len(same_room)} same-room, {len(tag_match)} tag-match = {len(result)} total"
    )
    return result


def is_port_free(port):
    """
    Check if a network port is available for new cable connections.

    This function determines port availability based on the port type and
    its current cable assignments. It handles both FrontPort and RearPort
    objects with their different connection patterns.

    Args:
        port (FrontPort|RearPort): The port object to check for availability

    Returns:
        bool: True if the port is free for use, False if already connected

    Port Type Handling:
    - RearPort: Checks if any link_peers exist (patch panel connections)
    - FrontPort: Checks if cable field is None (direct cable attachment)
    - Other types: Returns False for safety

    Example:
    ```python
    from dcim.models import FrontPort
    port = FrontPort.objects.get(device__name='odf-01', name='01')
    if is_port_free(port):
        print("Port is available for connection")
    ```

    Note:
        This function logs debug information to assist with troubleshooting
        port availability issues during path finding operations.
    """
    if isinstance(port, RearPort):
        # In NetBox 3.3+/4.x, `link_peers` is a list property (not a QuerySet)
        if getattr(port, "cable", None) is not None or getattr(port, "mark_connected", False):
            free = False
        else:
            peers = getattr(port, "link_peers", None)
            if peers is None:
                free = True
            elif hasattr(peers, "exists"):
                free = not peers.exists()
            else:
                free = not bool(peers)
    elif isinstance(port, FrontPort):
        free = getattr(port, "cable", None) is None and not getattr(port, "mark_connected", False)
    else:
        free = False
    return free


def _build_no_path_diagnostic(source, destination, fiber_type, max_jumps, device_graph, odf_devices):
    """
    Build a human-readable diagnostic dict explaining why no path was found.

    Returns:
        dict: A dict with key ``"no_path_diagnostic"`` containing structured
        information that the view/template can display to the user.
    """
    src_neighbors = device_graph.get(source.id, set())
    dst_neighbors = device_graph.get(destination.id, set())

    reasons = []

    if not src_neighbors:
        reasons.append(
            f"Source device \"{source.name}\" has no connections in the "
            f"{fiber_type.upper()} fiber graph (no matching cables and no "
            f"other ODF at the same location/rack)."
        )

    if not dst_neighbors:
        # Gather extra detail about the destination
        from dcim.models import RearPort as RP
        rp_info = []
        for rp in RP.objects.filter(device=destination).select_related("cable"):
            ct = rp.cable.type if rp.cable else None
            rp_info.append({"name": rp.name, "cable_type": ct})

        reasons.append(
            f"Destination device \"{destination.name}\" is isolated in the "
            f"{fiber_type.upper()} fiber graph. It is the only ODF at its "
            f"location/rack and has no tag-based connections to other ODFs."
        )

        # Check for cables with no type set that might be the missing link
        untyped = [r for r in rp_info if r["cable_type"] is None or r["cable_type"] == ""]
        typed_wrong = [r for r in rp_info if r["cable_type"] and not matches_fiber_type(r["cable_type"], fiber_type)]
        typed_match = [r for r in rp_info if r["cable_type"] and matches_fiber_type(r["cable_type"], fiber_type)]

        if untyped:
            ports_str = ", ".join(r["name"] for r in untyped)
            reasons.append(
                f"RearPort(s) with missing cable type: {ports_str}. "
                f"Setting the cable type in NetBox may restore connectivity."
            )
        if typed_wrong:
            ports_str = ", ".join(f'{r["name"]} ({r["cable_type"]})' for r in typed_wrong)
            reasons.append(
                f"RearPort(s) with different fiber type: {ports_str}."
            )
        if typed_match:
            ports_str = ", ".join(f'{r["name"]} ({r["cable_type"]})' for r in typed_match)
            reasons.append(
                f"RearPort(s) matching {fiber_type.upper()}: {ports_str} — "
                f"but the device at the other end may itself be disconnected "
                f"from the source's network island."
            )

    if src_neighbors and dst_neighbors:
        reasons.append(
            f"Both devices have connections, but they belong to separate "
            f"fiber network islands that are not linked within {max_jumps} jumps. "
            f"Try increasing max jumps, or check that intermediate ODF cables "
            f"have their type set correctly in NetBox."
        )

    fiber_label = "Singlemode (SMF)" if fiber_type == "smf" else "Multimode (MMF)"

    return {
        "no_path_diagnostic": {
            "source": source.name,
            "destination": destination.name,
            "fiber_type": fiber_type,
            "fiber_type_label": fiber_label,
            "max_jumps": max_jumps,
            "source_neighbor_count": len(src_neighbors),
            "destination_neighbor_count": len(dst_neighbors),
            "total_graph_devices": len(odf_devices),
            "reasons": reasons,
        }
    }


def _get_connected_rear_port_pairs(device_a_id, device_b_id, fiber_type):
    """
    Return a set of ``(rp_a_id, rp_b_id)`` tuples for RearPorts on ``device_a_id``
    and ``device_b_id`` that are physically joined by a cable compatible with
    ``fiber_type`` (including untyped/blank hybrid trunk cables).
    """
    rp_rows = (
        RearPort.objects.filter(device_id__in=[device_a_id, device_b_id], cable__isnull=False)
        .filter(
            fiber_type_q("cable__type", fiber_type)
            | Q(cable__type__isnull=True)
            | Q(cable__type="")
        )
        .values_list("id", "device_id", "cable_id")
    )
    by_cable = defaultdict(lambda: ([], []))
    for rp_id, dev_id, cable_id in rp_rows:
        if cable_id is None:
            continue
        if dev_id == device_a_id:
            by_cable[cable_id][0].append(rp_id)
        elif dev_id == device_b_id:
            by_cable[cable_id][1].append(rp_id)

    pairs = set()
    for a_rps, b_rps in by_cable.values():
        for rp_a in a_rps:
            for rp_b in b_rps:
                pairs.add((rp_a, rp_b))
    return pairs


def _are_devices_in_same_rack_or_room(device_a, device_b):
    """Return True if two devices share a rack or rack_room_number."""
    if not device_a or not device_b:
        return False
    if device_a.rack_id and device_b.rack_id and device_a.rack_id == device_b.rack_id:
        return True
    rack_a = getattr(device_a, "rack", None)
    rack_b = getattr(device_b, "rack", None)
    room_a = (getattr(rack_a, "custom_field_data", None) or {}).get("rack_room_number") if rack_a else None
    room_b = (getattr(rack_b, "custom_field_data", None) or {}).get("rack_room_number") if rack_b else None
    return bool(room_a and room_b and room_a == room_b)


def _are_devices_virtually_connectable(device_a, device_b):
    """Return True if two ODFs can be patched virtually (rack, room, location, or tags)."""
    if not device_a or not device_b:
        return False
    if device_a.location_id and device_b.location_id and device_a.location_id == device_b.location_id:
        return True
    return are_odfs_connectable(device_a, device_b)


def _attach_non_odf_to_graph(dev, device_graph, odf_devices, fiber_type, exclude_set=None):
    """Attach a non-ODF device (e.g. switch) to nearby ODFs in ``device_graph``."""
    if _is_odf(dev):
        return
    exclude_set = exclude_set or set()

    # 1) RearPort cable peers (rare for switches, handled without non-ORM prefetch)
    try:
        dev_cable_ids = list(
            RearPort.objects.filter(device_id=dev.id, cable__isnull=False)
            .filter(
                fiber_type_q("cable__type", fiber_type)
                | Q(cable__type__isnull=True)
                | Q(cable__type="")
            )
            .values_list("cable_id", flat=True)
        )
        if dev_cable_ids:
            peer_dev_ids = (
                RearPort.objects.filter(cable_id__in=dev_cable_ids, device_id__in=odf_devices.keys())
                .exclude(device_id=dev.id)
                .values_list("device_id", flat=True)
            )
            for peer_dev_id in peer_dev_ids:
                if peer_dev_id not in exclude_set:
                    device_graph[dev.id].add(peer_dev_id)
                    device_graph[peer_dev_id].add(dev.id)
    except Exception:
        pass

    # 2) Same-location and tag/room/rack proximity
    for other in odf_devices.values():
        if other.id == dev.id or other.id in exclude_set or not _is_odf(other):
            continue
        if _are_devices_virtually_connectable(dev, other):
            device_graph[dev.id].add(other.id)
            device_graph[other.id].add(dev.id)


def _find_port_path_for_devices(device_path, odf_devices, fiber_type, strand_count=1, exclude_port_ids=None):
    """
    Map a device-level BFS path to a validated FrontPort-level path.

    Shared by both ``find_fiber_path`` and ``find_fiber_path_excluding`` so
    Path 1 and Path 2 enforce identical physical and virtual connectivity rules:
    - Verifies actual RearPort-to-RearPort cabling and matching rear_port_position
      across trunk hops (preventing false matches on multi-RearPort ODFs).
    - Allows flexible FrontPort patching when devices are virtually connectable
      (same rack, room, location, or matching tags).
    - When ``strand_count >= 2``, verifies that the natural-order duplex partner
      port is also free, fiber-compatible, not excluded, and (for trunk hops)
      paired across the same RearPort trunk at a matching position.
    """
    exclude_port_ids = set(exclude_port_ids or ())

    # Step 3: Collect naturally ordered FrontPorts and eligible primary ports per device
    device_front_ports = {}
    rear_mapping = {}  # fp.id -> (rear_port_id, rear_port_position)
    partner_map = {}   # fp.id -> partner FrontPort (for duplex)
    port_by_id = {}

    for device_id in device_path:
        fp_qs = FrontPort.objects.filter(device_id=device_id).select_related("cable", "device")
        if HAS_PORT_MAPPING:
            fp_qs = fp_qs.prefetch_related("mappings")
        else:
            fp_qs = fp_qs.select_related("rear_port")

        all_ports = sorted(fp_qs, key=_natural_port_sort_key)
        for fp in all_ports:
            rear_mapping[fp.id] = get_front_port_rear_mapping(fp)
            port_by_id[fp.id] = fp

        eligible = []
        for idx, fp in enumerate(all_ports):
            if fp.id in exclude_port_ids:
                continue
            if not (is_port_free(fp) and is_port_fiber_type_compatible(fp, fiber_type)):
                continue
            if strand_count >= 2:
                if idx + 1 >= len(all_ports):
                    continue
                partner = all_ports[idx + 1]
                if partner.id in exclude_port_ids:
                    continue
                if not (is_port_free(partner) and is_port_fiber_type_compatible(partner, fiber_type)):
                    continue
                partner_map[fp.id] = partner
            eligible.append(fp)

        device_front_ports[device_id] = eligible

    # Step 4: Build FrontPort-to-FrontPort connections for each hop
    port_connections = defaultdict(list)
    for idx in range(len(device_path) - 1):
        current_device_id = device_path[idx]
        next_device_id = device_path[idx + 1]

        current_ports = device_front_ports.get(current_device_id, [])
        next_ports = device_front_ports.get(next_device_id, [])
        current_device = odf_devices[current_device_id]
        next_device = odf_devices[next_device_id]

        rear_pairs = _get_connected_rear_port_pairs(current_device_id, next_device_id, fiber_type)
        virtual_ok = _are_devices_virtually_connectable(current_device, next_device)
        same_rack_or_room = _are_devices_in_same_rack_or_room(current_device, next_device)

        logger.debug(
            f"Port connections {current_device.name} -> {next_device.name}: "
            f"rear_pairs={len(rear_pairs)}, virtual_ok={virtual_ok}, same_rack_or_room={same_rack_or_room}"
        )

        # 4a. Real RearPort-to-RearPort trunk matches (verified by RearPort pair + position)
        if rear_pairs:
            # Index next_ports by (rear_port_id, position) for O(N + M) matching
            next_by_rp_pos = defaultdict(list)
            for fp_next in next_ports:
                rp_next_id, pos_next = rear_mapping.get(fp_next.id, (None, None))
                if rp_next_id is not None and pos_next is not None:
                    next_by_rp_pos[(rp_next_id, pos_next)].append(fp_next)

            curr_to_next_rps = defaultdict(list)
            for rp_a, rp_b in rear_pairs:
                curr_to_next_rps[rp_a].append(rp_b)

            for fp_curr in current_ports:
                rp_curr_id, pos_curr = rear_mapping.get(fp_curr.id, (None, None))
                if rp_curr_id is None or pos_curr is None:
                    continue
                for rp_next_id in curr_to_next_rps.get(rp_curr_id, ()):
                    for fp_next in next_by_rp_pos.get((rp_next_id, pos_curr), ()):
                        if strand_count >= 2:
                            p_curr = partner_map.get(fp_curr.id)
                            p_next = partner_map.get(fp_next.id)
                            if not p_curr or not p_next:
                                continue
                            p_rp_curr, p_pos_curr = rear_mapping.get(p_curr.id, (None, None))
                            p_rp_next, p_pos_next = rear_mapping.get(p_next.id, (None, None))
                            if not (
                                p_pos_curr is not None
                                and p_pos_curr == p_pos_next
                                and (p_rp_curr, p_rp_next) in rear_pairs
                            ):
                                continue
                        port_connections[fp_curr.id].append(fp_next.id)

        # 4b. Virtual patchable connections (same rack/room/location/tags).
        #     Allowed whenever there is no rear trunk between the pair, OR when
        #     the two ODFs share the same rack/room (local front-side jumper).
        if virtual_ok and (not rear_pairs or same_rack_or_room):
            for fp_curr in current_ports:
                existing_targets = set(port_connections[fp_curr.id])
                for fp_next in next_ports:
                    if fp_next.id not in existing_targets:
                        port_connections[fp_curr.id].append(fp_next.id)

    # Step 5: BFS through FrontPorts
    debug_on = logger.isEnabledFor(logging.DEBUG)
    visited_ports = set()
    port_queue = deque()
    for fp in device_front_ports.get(device_path[0], []):
        port_queue.append({"port_id": fp.id, "path": [fp], "device_idx": 0})
        if debug_on:
            logger.debug(f"Starting port traversal from port {fp.id} ({fp.device.name}/{fp.name})")

    while port_queue:
        node = port_queue.popleft()
        current_port_id = node["port_id"]
        path = node["path"]
        device_idx = node["device_idx"]

        if current_port_id in visited_ports:
            continue
        visited_ports.add(current_port_id)

        if device_idx == len(device_path) - 1:
            if debug_on:
                logger.debug("Path found through ports:")
                for port in path:
                    logger.debug(f"{port.device.name}/{port.name}")
            return path, path[0].id, path[-1].id

        for next_port_id in port_connections.get(current_port_id, []):
            next_port = port_by_id.get(next_port_id)
            if next_port is None:
                continue
            if next_port not in path:
                port_queue.append({"port_id": next_port_id, "path": path + [next_port], "device_idx": device_idx + 1})

    logger.debug("No path found through FrontPorts")
    return None


def _collect_path_port_ids(path, strand_count=1):
    """Collect FrontPort IDs used by ``path`` (including duplex partners when strand_count >= 2)."""
    used_ids = set()
    if not path:
        return used_ids
    for fp in path:
        used_ids.add(fp.id)
        if strand_count >= 2:
            partner = get_duplex_partner_port(fp, strand_count)
            if partner is not None:
                used_ids.add(partner.id)
    return used_ids


def find_fiber_path(source_device, destination_device, max_jumps, fiber_type, strand_count=1, exclude_port_ids=None):
    """
    Find the shortest fiber path between two devices using breadth-first search.

    Returns:
        tuple or dict or None:
            - If path found: ``(port_path, first_port_id, last_port_id)``
            - If no path found at device level: a ``dict`` with key ``"no_path_diagnostic"``
            - ``None`` if no free compatible FrontPorts exist along the device path
    """
    logger.debug(
        f"Finding fiber path from {source_device.name} to {destination_device.name} "
        f"with max_jumps={max_jumps}, fiber_type={fiber_type}, strand_count={strand_count}"
    )

    if source_device.id == destination_device.id:
        fiber_label = "Singlemode (SMF)" if fiber_type == "smf" else "Multimode (MMF)"
        return {
            "no_path_diagnostic": {
                "source": source_device.name,
                "destination": destination_device.name,
                "fiber_type": fiber_type,
                "fiber_type_label": fiber_label,
                "max_jumps": max_jumps,
                "source_neighbor_count": 0,
                "destination_neighbor_count": 0,
                "total_graph_devices": 0,
                "reasons": ["Source and destination devices must be different."],
            }
        }

    # Step 1: Get cached ODF device graph (built once, invalidated by signals)
    from .cache import get_device_graph, get_odf_device_map
    cached_graph = get_device_graph(fiber_type)
    device_graph = defaultdict(set)
    for k, v in cached_graph.items():
        device_graph[k] = set(v)

    odf_devices = get_odf_device_map(fiber_type)  # mutable copy
    odf_devices[source_device.id] = source_device
    odf_devices[destination_device.id] = destination_device
    logger.debug(f"Loaded {len(odf_devices)} devices for graph (from cache + source/dest)")

    # Step 1b: Add edges from non-ODF source/destination to nearby ODFs
    _attach_non_odf_to_graph(source_device, device_graph, odf_devices, fiber_type)
    _attach_non_odf_to_graph(destination_device, device_graph, odf_devices, fiber_type)

    # Connectivity diagnostics for source and destination
    src_in_graph = source_device.id in device_graph
    dst_in_graph = destination_device.id in device_graph
    src_neighbors = device_graph.get(source_device.id, set())
    dst_neighbors = device_graph.get(destination_device.id, set())
    logger.debug(
        f"Source {source_device.name} (id={source_device.id}): in_graph={src_in_graph}, "
        f"neighbor_count={len(src_neighbors)}"
    )
    logger.debug(
        f"Destination {destination_device.name} (id={destination_device.id}): in_graph={dst_in_graph}, "
        f"neighbor_count={len(dst_neighbors)}"
    )
    if not dst_in_graph or len(dst_neighbors) == 0:
        logger.warning(
            f"Destination device {destination_device.name} is ISOLATED in the device graph for '{fiber_type}'."
        )
        return _build_no_path_diagnostic(
            source_device, destination_device, fiber_type, max_jumps,
            device_graph, odf_devices,
        )

    # Step 2: BFS through device graph
    def bfs(start_device_id, end_device_id):
        queue = deque([(start_device_id, [start_device_id], 0)])
        visited = set()
        while queue:
            current_device_id, path, jumps = queue.popleft()
            if current_device_id == end_device_id:
                return path
            if current_device_id in visited or jumps >= max_jumps:
                continue
            visited.add(current_device_id)
            for neighbor_id in device_graph.get(current_device_id, ()):
                if neighbor_id not in visited:
                    queue.append((neighbor_id, path + [neighbor_id], jumps + 1))
        return None

    device_path = bfs(source_device.id, destination_device.id)
    if not device_path:
        logger.debug(
            f"No path found between Device {source_device.name} and Device {destination_device.name} within {max_jumps} jumps"
        )
        return _build_no_path_diagnostic(
            source_device, destination_device, fiber_type, max_jumps,
            device_graph, odf_devices,
        )

    logger.debug(f"Device path found: {' -> '.join([odf_devices[dev_id].name for dev_id in device_path])}")

    # Steps 3-5: Map device path to validated FrontPort path
    return _find_port_path_for_devices(
        device_path,
        odf_devices,
        fiber_type,
        strand_count=strand_count,
        exclude_port_ids=exclude_port_ids,
    )


def find_two_fiber_paths(source_device, destination_device, max_jumps, fiber_type, strand_count=1):
    """
    Returns up to two distinct paths by first finding one path, then removing
    its intermediate ODF devices and used FrontPorts (including duplex partners)
    before finding a second path.
    """
    result1 = find_fiber_path(source_device, destination_device, max_jumps, fiber_type, strand_count=strand_count)
    if not result1 or isinstance(result1, dict):
        logger.debug(f"Could not find even a single path from {source_device.name} to {destination_device.name}")
        return (result1, None) if isinstance(result1, dict) else (None, None)

    path1, _, _ = result1

    exclude_device_ids = {
        port.device.id
        for port in path1
        if port.device.id != source_device.id and port.device.id != destination_device.id
    }
    exclude_port_ids = _collect_path_port_ids(path1, strand_count=strand_count)

    logger.debug(
        f"Excluding {len(exclude_device_ids)} devices and {len(exclude_port_ids)} ports for the second path"
    )

    result2 = find_fiber_path_excluding(
        source_device,
        destination_device,
        max_jumps,
        fiber_type,
        exclude_device_ids,
        strand_count=strand_count,
        exclude_port_ids=exclude_port_ids,
    )

    return (result1, result2)


def find_fiber_path_excluding(
    source_device,
    destination_device,
    max_jumps,
    fiber_type,
    exclude_ids,
    strand_count=1,
    exclude_port_ids=None,
):
    """
    Performs BFS similar to ``find_fiber_path`` while excluding devices in
    ``exclude_ids`` and FrontPorts in ``exclude_port_ids``.
    """
    logger.debug(
        f"Finding path (excluding) from {source_device.name} to {destination_device.name}, "
        f"max_jumps={max_jumps}, fiber_type={fiber_type}, excluding {len(exclude_ids)} devices."
    )

    if source_device.id == destination_device.id:
        return None

    from .cache import get_device_graph, get_odf_device_map
    cached_graph = get_device_graph(fiber_type)
    exclude_set = set(exclude_ids) - {source_device.id, destination_device.id}
    device_graph = defaultdict(set)
    for node, neighbors in cached_graph.items():
        if node in exclude_set:
            continue
        device_graph[node] = {n for n in neighbors if n not in exclude_set}

    odf_devices = get_odf_device_map(fiber_type)
    odf_devices[source_device.id] = source_device
    odf_devices[destination_device.id] = destination_device

    _attach_non_odf_to_graph(source_device, device_graph, odf_devices, fiber_type, exclude_set=exclude_set)
    _attach_non_odf_to_graph(destination_device, device_graph, odf_devices, fiber_type, exclude_set=exclude_set)

    def bfs(start, goal):
        q = deque([(start, [start], 0)])
        visited = set()
        while q:
            current, path, jumps = q.popleft()
            if current == goal:
                return path
            if current in visited or jumps >= max_jumps:
                continue
            visited.add(current)
            for nei in device_graph.get(current, ()):
                if nei not in visited:
                    q.append((nei, path + [nei], jumps + 1))
        return None

    dev_path_ids = bfs(source_device.id, destination_device.id)
    if not dev_path_ids:
        logger.debug("No path found in find_fiber_path_excluding.")
        return None

    logger.debug("Device path (excluding) found: " + " -> ".join([odf_devices[d].name for d in dev_path_ids]))

    return _find_port_path_for_devices(
        dev_path_ids,
        odf_devices,
        fiber_type,
        strand_count=strand_count,
        exclude_port_ids=exclude_port_ids,
    )


# ── Switch-to-Switch wrapper functions ──────────────────────────────────────

def _is_odf(device):
    """Return True if the device has role slug 'odf'."""
    return getattr(device, 'role', None) and getattr(device.role, 'slug', '') == 'odf'


def find_fiber_path_for_switches(source_device, destination_device, max_jumps, fiber_type, strand_count=1):
    """
    High-level wrapper that accepts any device (switch or ODF) as source/destination.

    If source or destination is not an ODF, the function resolves nearby ODFs
    (same rack → same room → matching tags) and tries all combinations,
    returning the shortest path found.

    Returns:
        dict with keys:
            'result': tuple (path, src_port_id, dst_port_id) or diagnostic dict or None
            'source_odf': Device — the ODF used as BFS source (None if source was already ODF)
            'destination_odf': Device — the ODF used as BFS dest (None if dest was already ODF)
            'source_odfs_tried': list of ODF devices tried for source
            'destination_odfs_tried': list of ODF devices tried for destination
    """
    source_is_odf = _is_odf(source_device)
    dest_is_odf = _is_odf(destination_device)

    # Build candidate lists
    if source_is_odf:
        source_odfs = [source_device]
    else:
        source_odfs = find_nearby_odfs(source_device, fiber_type=fiber_type)
        if not source_odfs:
            fiber_label = "Singlemode (SMF)" if fiber_type == "smf" else "Multimode (MMF)"
            logger.warning(f"No nearby ODFs found for source switch {source_device.name}")
            return {
                'result': {
                    'no_path_diagnostic': {
                        'source': source_device.name,
                        'destination': destination_device.name,
                        'fiber_type': fiber_type,
                        'fiber_type_label': fiber_label,
                        'max_jumps': max_jumps,
                        'source_neighbor_count': 0,
                        'destination_neighbor_count': 0,
                        'total_graph_devices': 0,
                        'reasons': [
                            f"No nearby ODF found for source device '{source_device.name}'.",
                            "Make sure there is an ODF in the same rack, same room, or with matching tags.",
                        ],
                    }
                },
                'source_odf': None,
                'destination_odf': None,
                'source_odfs_tried': [],
                'destination_odfs_tried': [],
            }

    if dest_is_odf:
        dest_odfs = [destination_device]
    else:
        dest_odfs = find_nearby_odfs(destination_device, fiber_type=fiber_type)
        if not dest_odfs:
            fiber_label = "Singlemode (SMF)" if fiber_type == "smf" else "Multimode (MMF)"
            logger.warning(f"No nearby ODFs found for destination switch {destination_device.name}")
            return {
                'result': {
                    'no_path_diagnostic': {
                        'source': source_device.name,
                        'destination': destination_device.name,
                        'fiber_type': fiber_type,
                        'fiber_type_label': fiber_label,
                        'max_jumps': max_jumps,
                        'source_neighbor_count': 0,
                        'destination_neighbor_count': 0,
                        'total_graph_devices': 0,
                        'reasons': [
                            f"No nearby ODF found for destination device '{destination_device.name}'.",
                            "Make sure there is an ODF in the same rack, same room, or with matching tags.",
                        ],
                    }
                },
                'source_odf': None,
                'destination_odf': None,
                'source_odfs_tried': source_odfs,
                'destination_odfs_tried': [],
            }

    logger.debug(
        f"Switch path search: {source_device.name} → trying {len(source_odfs)} source ODFs, "
        f"{len(dest_odfs)} dest ODFs"
    )

    # Pre-filter: skip destination ODFs that are completely isolated in the cached graph.
    # An ODF absent from the graph (or with no neighbors) has no cable connections and no
    # virtual connections to any other ODF — find_fiber_path will always fail for it and
    # the full BFS traversal would be wasted work.
    from .cache import get_device_graph as _get_cached_graph
    _cached_graph = _get_cached_graph(fiber_type)
    _reachable_dest = [d for d in dest_odfs if _cached_graph.get(d.id)]
    if _reachable_dest:
        dest_odfs_for_search = _reachable_dest
        skipped = len(dest_odfs) - len(_reachable_dest)
        if skipped:
            logger.debug(f"Pre-filtered {skipped} isolated dest ODFs (not in {fiber_type} graph)")
    else:
        dest_odfs_for_search = dest_odfs  # fallback: try all if none are in graph

    # Try all combos, keep the shortest.
    # Early-exit: the theoretical minimum is 2 ports (one direct ODF→ODF rear hop).
    # Once we hit that we cannot improve, so break out of both loops.
    best_result = None
    best_path_len = float('inf')
    best_src_odf = None
    best_dst_odf = None
    last_diagnostic = None

    for src_odf in source_odfs:
        if best_path_len <= 2:
            break
        for dst_odf in dest_odfs_for_search:
            if src_odf.id == dst_odf.id:
                continue  # Skip same ODF as source and destination

            result = find_fiber_path(src_odf, dst_odf, max_jumps, fiber_type, strand_count=strand_count)

            if result and isinstance(result, tuple):
                path, s_id, d_id = result
                if len(path) < best_path_len:
                    best_result = result
                    best_path_len = len(path)
                    best_src_odf = src_odf
                    best_dst_odf = dst_odf
                    if best_path_len <= 2:
                        break  # cannot get any shorter
            elif result and isinstance(result, dict):
                last_diagnostic = result

    if best_result:
        logger.debug(
            f"Best path for switches: {source_device.name} → {best_src_odf.name} → ... → "
            f"{best_dst_odf.name} → {destination_device.name} ({best_path_len} ports)"
        )
    else:
        logger.debug(f"No path found for any ODF combination between {source_device.name} and {destination_device.name}")

    return {
        'result': best_result if best_result else (last_diagnostic if last_diagnostic else None),
        'source_odf': best_src_odf if not source_is_odf else None,
        'destination_odf': best_dst_odf if not dest_is_odf else None,
        'source_odfs_tried': source_odfs if not source_is_odf else [],
        'destination_odfs_tried': dest_odfs if not dest_is_odf else [],  # original list for UI
    }


def find_two_fiber_paths_for_switches(source_device, destination_device, max_jumps, fiber_type, strand_count=1):
    """
    Find two distinct paths between switches via nearby ODFs.

    For redundancy, the second path prefers different source/destination ODFs.

    Returns:
        dict with keys:
            'result1': tuple or diagnostic dict or None
            'result2': tuple or None
            'source_odf1' / 'destination_odf1': ODFs used for path 1
            'source_odf2' / 'destination_odf2': ODFs used for path 2
            'source_odfs_tried' / 'destination_odfs_tried': all candidates
    """
    source_is_odf = _is_odf(source_device)
    dest_is_odf = _is_odf(destination_device)

    source_odfs = [source_device] if source_is_odf else find_nearby_odfs(source_device, fiber_type=fiber_type)
    dest_odfs = [destination_device] if dest_is_odf else find_nearby_odfs(destination_device, fiber_type=fiber_type)

    if not source_odfs:
        fiber_label = "Singlemode (SMF)" if fiber_type == "smf" else "Multimode (MMF)"
        return {
            'result1': {'no_path_diagnostic': {
                'source': source_device.name, 'destination': destination_device.name,
                'fiber_type': fiber_type, 'fiber_type_label': fiber_label,
                'max_jumps': max_jumps, 'source_neighbor_count': 0,
                'destination_neighbor_count': 0, 'total_graph_devices': 0,
                'reasons': [
                    f"No nearby ODF found for source device '{source_device.name}'.",
                    "Make sure there is an ODF in the same rack, same room, or with matching tags.",
                ],
            }},
            'result2': None,
            'source_odf1': None, 'destination_odf1': None,
            'source_odf2': None, 'destination_odf2': None,
            'source_odfs_tried': [], 'destination_odfs_tried': dest_odfs,
        }
    if not dest_odfs:
        fiber_label = "Singlemode (SMF)" if fiber_type == "smf" else "Multimode (MMF)"
        return {
            'result1': {'no_path_diagnostic': {
                'source': source_device.name, 'destination': destination_device.name,
                'fiber_type': fiber_type, 'fiber_type_label': fiber_label,
                'max_jumps': max_jumps, 'source_neighbor_count': 0,
                'destination_neighbor_count': 0, 'total_graph_devices': 0,
                'reasons': [
                    f"No nearby ODF found for destination device '{destination_device.name}'.",
                    "Make sure there is an ODF in the same rack, same room, or with matching tags.",
                ],
            }},
            'result2': None,
            'source_odf1': None, 'destination_odf1': None,
            'source_odf2': None, 'destination_odf2': None,
            'source_odfs_tried': source_odfs, 'destination_odfs_tried': [],
        }

    # ── Path 1: find the best (shortest) path across all ODF combos ──
    # Pre-filter isolated dest ODFs (same logic as find_fiber_path_for_switches)
    from .cache import get_device_graph as _get_cached_graph2
    _cached_graph2 = _get_cached_graph2(fiber_type)
    _reachable_dest2 = [d for d in dest_odfs if _cached_graph2.get(d.id)]
    dest_odfs_for_search2 = _reachable_dest2 if _reachable_dest2 else dest_odfs

    best1 = None
    best1_len = float('inf')
    best_src1 = None
    best_dst1 = None
    last_diag = None

    for src_odf in source_odfs:
        if best1_len <= 2:
            break
        for dst_odf in dest_odfs_for_search2:
            if src_odf.id == dst_odf.id:
                continue
            result = find_fiber_path(src_odf, dst_odf, max_jumps, fiber_type, strand_count=strand_count)
            if result and isinstance(result, tuple):
                path, s_id, d_id = result
                if len(path) < best1_len:
                    best1 = result
                    best1_len = len(path)
                    best_src1 = src_odf
                    best_dst1 = dst_odf
                    if best1_len <= 2:
                        break
            elif result and isinstance(result, dict):
                last_diag = result

    if not best1:
        return {
            'result1': last_diag, 'result2': None,
            'source_odf1': None, 'destination_odf1': None,
            'source_odf2': None, 'destination_odf2': None,
            'source_odfs_tried': source_odfs, 'destination_odfs_tried': dest_odfs,
        }

    # ── Path 2: prefer different ODFs for redundancy ──
    # Collect device IDs and FrontPort IDs used in path 1 (exclude source/dest ODFs from device exclusion)
    path1_ports = best1[0]
    exclude_device_ids = {
        port.device.id
        for port in path1_ports
        if port.device.id != best_src1.id and port.device.id != best_dst1.id
    }
    exclude_port_ids = _collect_path_port_ids(path1_ports, strand_count=strand_count)

    best2 = None
    best2_len = float('inf')
    best_src2 = None
    best_dst2 = None

    # First try: prefer different ODFs
    for src_odf in source_odfs:
        if best2_len <= 2:
            break
        for dst_odf in dest_odfs_for_search2:
            if src_odf.id == dst_odf.id:
                continue
            # Prefer different ODF than path 1
            if src_odf.id == best_src1.id and dst_odf.id == best_dst1.id:
                continue
            result = find_fiber_path_excluding(
                src_odf,
                dst_odf,
                max_jumps,
                fiber_type,
                exclude_device_ids,
                strand_count=strand_count,
                exclude_port_ids=exclude_port_ids,
            )
            if result and isinstance(result, tuple):
                path, s_id, d_id = result
                if len(path) < best2_len:
                    best2 = result
                    best2_len = len(path)
                    best_src2 = src_odf
                    best_dst2 = dst_odf
                    if best2_len <= 2:
                        break

    # Fallback: if no different-ODF path, allow same ODFs with excluded intermediates and ports
    if not best2 and best_src1 and best_dst1:
        result = find_fiber_path_excluding(
            best_src1,
            best_dst1,
            max_jumps,
            fiber_type,
            exclude_device_ids,
            strand_count=strand_count,
            exclude_port_ids=exclude_port_ids,
        )
        if result and isinstance(result, tuple):
            best2 = result
            best_src2 = best_src1
            best_dst2 = best_dst1

    return {
        'result1': best1,
        'result2': best2,
        'source_odf1': best_src1 if not source_is_odf else None,
        'destination_odf1': best_dst1 if not dest_is_odf else None,
        'source_odf2': best_src2 if not source_is_odf else None,
        'destination_odf2': best_dst2 if not dest_is_odf else None,
        'source_odfs_tried': source_odfs if not source_is_odf else [],
        'destination_odfs_tried': dest_odfs if not dest_is_odf else [],
    }


def _get_foreground_color(bg_hex, dark='303030', light='ffffff'):
    """
    Return a suitable foreground (text) color for a given background color.
    Uses luminance to decide between dark and light text.
    """
    bg_hex = bg_hex.lstrip('#')
    try:
        r, g, b = int(bg_hex[0:2], 16), int(bg_hex[2:4], 16), int(bg_hex[4:6], 16)
    except (ValueError, IndexError):
        return dark
    luminance = (0.299 * r + 0.587 * g + 0.114 * b) / 255
    return dark if luminance > 0.5 else light


# --- NetBox-style SVG cable trace CSS (embedded in each SVG) ---
_TRACE_CSS = """:root{
  --nbx-trace-bg: var(--tblr-bg-surface-secondary);
  --nbx-trace-color: #000;
  --nbx-trace-node-bg: #e9ecef;
  --nbx-trace-termination-bg: #f8f9fa;
  --nbx-trace-cable-shadow: #343a40;
  --nbx-trace-attachment: #ced4da
}
:root[data-bs-theme=dark]{
  --nbx-trace-bg: rgb(27, 41, 58);
  --nbx-trace-color: #fff;
  --nbx-trace-node-bg: #212529;
  --nbx-trace-termination-bg: #343a40;
  --nbx-trace-cable-shadow: #e9ecef;
  --nbx-trace-attachment: #6c757d
}
*{font-family:system-ui,-apple-system,Segoe UI,Roboto,Helvetica Neue,Noto Sans,Liberation Sans,Arial,sans-serif,"Apple Color Emoji","Segoe UI Emoji",Segoe UI Symbol,"Noto Color Emoji";font-size:.875rem}
text{text-anchor:middle;dominant-baseline:middle}
text:not([fill]){fill:var(--nbx-trace-color)}
text.bold{font-weight:700}
svg{background-color:var(--nbx-trace-bg)}
svg rect{fill:var(--nbx-trace-node-bg);stroke:#606060;stroke-width:1}
svg rect .termination{fill:var(--nbx-trace-termination-bg)}
svg .connector text{text-anchor:start}
svg .connector-label text{text-anchor:start}
svg line{stroke-width:5px}
svg polyline{fill:none;stroke-width:5px}
svg .cable-shadow{stroke:var(--nbx-trace-cable-shadow);stroke-width:7px}
svg line.wireless-link{stroke:var(--nbx-trace-attachment);stroke-dasharray:4px 12px;stroke-linecap:round}
svg line.attachment{stroke:var(--nbx-trace-attachment);stroke-dasharray:5px}
"""

# Layout constants matching NetBox's CableTraceSVG
_OFFSET = 0.5
_PADDING = 10
_LINE_HEIGHT = 20
_FANOUT_HEIGHT = 35
_FANOUT_LEG_HEIGHT = 15
_CABLE_HEIGHT = 5 * _LINE_HEIGHT + _FANOUT_HEIGHT + _FANOUT_LEG_HEIGHT


def _get_cable_color(cable):
    """Return the hex color for a cable based on its type."""
    if cable is None:
        return '9e9e9e'
    cable_type = getattr(cable, 'type', None) or ''
    if cable_type.startswith('smf'):
        return 'f4e542'  # Yellow for SMF
    elif cable_type.startswith('mmf'):
        return 'ff9800'  # Orange for MMF
    color = getattr(cable, 'color', '') or ''
    if color:
        return color.lstrip('#')
    return '9e9e9e'  # Default grey


def _get_device_color(device):
    """Return device role color or default grey."""
    try:
        role = getattr(device, 'role', None) or getattr(device, 'device_role', None)
        if role and hasattr(role, 'color') and role.color:
            return role.color.lstrip('#')
    except Exception:
        pass
    return '9e9e9e'


def _get_device_labels(device):
    """Return list of text labels for a device, matching NetBox's format."""
    labels = [str(device.name or device)]
    try:
        labels.append(f'{device.device_type.manufacturer} {device.device_type}')
    except Exception:
        labels.append(str(getattr(device, 'device_type', '')))
    location_label = str(device.site) if device.site else ''
    if device.location:
        location_label += f' / {device.location}'
    if device.rack:
        location_label += f' / {device.rack}'
    if getattr(device, 'position', None):
        location_label += f' / {device.get_face_display()}'
        location_label += f' / U{device.position}'
    if location_label:
        labels.append(location_label)
    return labels


def _get_cable_labels(cable):
    """Return (labels, description) for a cable connector, matching NetBox's format."""
    if cable is None:
        return ['No cable'], ['Not connected']
    labels = [f'Cable {cable}', cable.get_status_display()]
    description = [f'Link {cable}', cable.get_status_display()]
    if cable.type:
        description.append(cable.get_type_display())
    if cable.length and cable.length_unit:
        description.append(f'{cable.length} {cable.get_length_unit_display()}')
    return labels, description


def generate_fiber_path_svg(path, strand_count=2, base_url=''):
    """
    Generate SVG visualization of a fiber path in NetBox's built-in cable trace style.

    Produces an SVG that matches the look-and-feel of NetBox's CableTraceSVG:
    - CSS variables for light/dark mode
    - Device boxes with role-based colours
    - Port termination boxes (FrontPort / RearPort)
    - Cable connector lines with shadow borders and fan-in/fan-out polylines
    - Clickable hyperlinks with tooltip descriptions

    Args:
        path: List of FrontPort/Interface objects representing the fiber path
        strand_count: Number of fiber strands (1 for simplex, 2 for duplex)
        base_url: Base URL prefix for hyperlinks (e.g. 'https://netbox.example.com')

    Returns:
        str: SVG XML as string
    """
    from svgwrite.container import Group, Hyperlink
    from svgwrite.shapes import Line, Polyline, Rect
    from svgwrite.text import Text

    if not path:
        return ''

    width = 400  # Match NetBox default
    cursor = _OFFSET  # Track y-position

    # Collect all SVG elements in draw order (connectors behind, objects on top)
    parent_objects = []
    terminations = []
    connectors = []
    cable_labels = []  # drawn last so cable text is never hidden behind device boxes
    occupied_intervals = []

    # ---- Helper: draw a device (parent object) node ----
    def draw_device_node(device, x, w, y_pos):
        color = _get_device_color(device)
        labels = _get_device_labels(device)
        try:
            url = f'{base_url}{device.get_absolute_url()}'
        except Exception:
            url = '#'
        link = Hyperlink(href=url, target='_parent')
        box_width = w - 2
        box_height = _PADDING + _LINE_HEIGHT * len(labels) + _PADDING
        box = Rect(
            insert=(x + _OFFSET, y_pos),
            size=(box_width, box_height),
            rx=10,
            class_='parent-object',
            style=f'fill: #{color}',
        )
        link.add(box)
        occupied_intervals.append((y_pos, y_pos + box_height))
        text_color = f'#{_get_foreground_color(color)}'
        text_cursor = y_pos + _PADDING
        for i, label in enumerate(labels):
            text_cursor += _LINE_HEIGHT
            t = Text(
                label,
                insert=(x + w / 2, text_cursor - _LINE_HEIGHT / 2),
                fill=text_color,
                class_='bold' if i == 0 else [],
            )
            link.add(t)
        box_info = {'x': x + _OFFSET, 'y': y_pos, 'width': box_width, 'height': box_height}
        return link, box_info

    # ---- Helper: draw a termination (port) node ----
    def draw_port_node(port, x, w, y_pos, radius=5):
        port_label = str(port.name)
        try:
            url = f'{base_url}{port.get_absolute_url()}'
        except Exception:
            url = '#'
        # Determine fill: green (#4caf50) for RearPorts, light (#f0f0f0) for FrontPorts
        is_rear = hasattr(port, '_meta') and port._meta.model_name == 'rearport'
        color = '4caf50' if is_rear else 'f0f0f0'
        text_color = '#ffffff' if is_rear else '#303030'
        link = Hyperlink(href=url, target='_parent')
        box_width = w - 2
        box_height = _PADDING + _LINE_HEIGHT + _PADDING
        box = Rect(
            insert=(x + _OFFSET, y_pos),
            size=(box_width, box_height),
            rx=radius,
            class_='parent-object',
            style=f'fill: #{color}',
        )
        link.add(box)
        occupied_intervals.append((y_pos, y_pos + box_height))
        t = Text(
            port_label,
            insert=(x + w / 2, y_pos + box_height / 2),
            fill=text_color,
            class_='bold',
        )
        link.add(t)
        box_info = {'x': x + _OFFSET, 'y': y_pos, 'width': box_width, 'height': box_height}
        return link, box_info

    # ---- Helper: draw a cable connector between two y-positions ----
    def draw_cable_connector(cable, start_pos, end_pos):
        """Return cable lines and deferred label data for final placement."""
        color = _get_cable_color(cable)
        labels, description = _get_cable_labels(cable) if cable else (['No cable'], ['Not connected'])
        # Lines group (drawn behind device/port boxes)
        lines_group = Group(class_='connector')
        shadow = Line(start=start_pos, end=end_pos, class_='cable-shadow')
        lines_group.add(shadow)
        cable_line = Line(start=start_pos, end=end_pos, style=f'stroke: #{color}')
        lines_group.add(cable_line)

        label_data = {
            'cable': cable,
            'labels': labels,
            'description': description,
            'start_pos': start_pos,
            'end_pos': end_pos,
        }
        return lines_group, label_data

    def find_cable_label_midpoint(start_pos, end_pos, label_count):
        """Find a label midpoint inside the cable span, avoiding drawn boxes."""
        start_y = min(start_pos[1], end_pos[1]) + _PADDING
        end_y = max(start_pos[1], end_pos[1]) - _PADDING
        label_height = max(_LINE_HEIGHT, _LINE_HEIGHT * label_count)

        if end_y - start_y < label_height:
            return (start_pos[1] + end_pos[1]) / 2

        free_ranges = [(start_y, end_y)]
        for occupied_start, occupied_end in occupied_intervals:
            occupied_start -= _PADDING / 2
            occupied_end += _PADDING / 2
            next_ranges = []
            for free_start, free_end in free_ranges:
                if occupied_end <= free_start or occupied_start >= free_end:
                    next_ranges.append((free_start, free_end))
                    continue
                if occupied_start > free_start:
                    next_ranges.append((free_start, occupied_start))
                if occupied_end < free_end:
                    next_ranges.append((occupied_end, free_end))
            free_ranges = next_ranges

        desired_midpoint = (start_pos[1] + end_pos[1]) / 2
        usable_ranges = [
            (free_start, free_end)
            for free_start, free_end in free_ranges
            if free_end - free_start >= label_height
        ]
        if not usable_ranges:
            if free_ranges:
                widest_range = max(free_ranges, key=lambda free_range: free_range[1] - free_range[0])
                return (widest_range[0] + widest_range[1]) / 2
            return desired_midpoint

        def midpoint_for_range(free_range):
            free_start, free_end = free_range
            min_midpoint = free_start + label_height / 2
            max_midpoint = free_end - label_height / 2
            return min(max(desired_midpoint, min_midpoint), max_midpoint)

        best_range = min(
            usable_ranges,
            key=lambda free_range: abs(midpoint_for_range(free_range) - desired_midpoint),
        )
        return midpoint_for_range(best_range)

    def draw_cable_label(label_data):
        cable = label_data['cable']
        labels = label_data['labels']
        description = label_data['description']
        start_pos = label_data['start_pos']
        end_pos = label_data['end_pos']

        group = Group(class_='connector-label')
        if cable:
            try:
                url = f'{base_url}{cable.get_absolute_url()}'
            except Exception:
                url = '#'
        else:
            url = '#'
        link = Hyperlink(href=url, target='_parent')
        link.set_desc('\n'.join(description))
        mid_y = find_cable_label_midpoint(start_pos, end_pos, len(labels))
        x_coord = (start_pos[0] + end_pos[0]) / 2 + _PADDING
        label_cursor = mid_y - (_LINE_HEIGHT * len(labels)) / 2
        for i, label in enumerate(labels):
            label_cursor += _LINE_HEIGHT
            t = Text(
                label,
                insert=(x_coord, label_cursor - _LINE_HEIGHT / 2),
                class_='bold' if i == 0 else [],
            )
            link.add(t)
        group.add(link)
        return group

    # ---- Helper: draw fan-in/fan-out polylines ----
    def draw_fanout(center_point, port_boxes, color, going_down=True):
        """Draw polylines fanning from center to each port box center."""
        result = []
        for box in port_boxes:
            bx = box['x'] + box['width'] / 2
            if going_down:
                by = box['y']
                leg_end = (bx, by - _FANOUT_LEG_HEIGHT)
            else:
                by = box['y'] + box['height']
                leg_end = (bx, by + _FANOUT_LEG_HEIGHT)
            points = [(bx, by), leg_end, center_point]
            result.append(Polyline(points=points, class_='cable-shadow'))
            result.append(Polyline(points=points, style=f'stroke: #{color}'))
        return result

    # ================================================================
    # Build the trace visualization, walking through pairs of ports
    # ================================================================
    # Group ports by device to track device transitions
    segments = []  # Each: (device, port, rearport, cable_to_next)
    prev_device = None

    for idx, port in enumerate(path):
        device = port.device
        model_name = getattr(getattr(port, '_meta', None), 'model_name', '')
        next_port = path[idx + 1] if idx + 1 < len(path) else None
        next_model_name = getattr(getattr(next_port, '_meta', None), 'model_name', '') if next_port else ''

        # Find the RearPort this FrontPort maps to
        rear_port = None
        try:
            if model_name == 'frontport' and HAS_PORT_MAPPING:
                # NetBox 4.5+: use PortMapping to find RearPort.
                # Use .all() to respect the prefetch cache; .first() bypasses it.
                mapping = next(iter(port.mappings.all()), None)
                if mapping:
                    rear_port = mapping.rear_port
            elif model_name == 'frontport':
                # NetBox <=4.4: direct field
                rear_port = getattr(port, 'rear_port', None)
        except Exception:
            pass

        # Find cable between this segment and the next
        cable_to_next = None
        cable_kind = None
        direct_cable = getattr(port, 'cable', None)
        if direct_cable and (model_name == 'interface' or next_model_name == 'interface'):
            cable_to_next = direct_cable
            cable_kind = 'direct'
        elif rear_port and rear_port.cable:
            cable_to_next = rear_port.cable
            cable_kind = 'rear'

        segments.append({
            'device': device,
            'frontport': port,
            'rearport': rear_port,
            'cable': cable_to_next,
            'cable_kind': cable_kind,
        })

    # Helper to get duplex FrontPort pair (natural sort order)
    def _get_duplex_fps(fp, device):
        if not isinstance(fp, FrontPort):
            return [fp]
        if strand_count < 2:
            return [fp]
        try:
            device_fps = sorted(FrontPort.objects.filter(device=device), key=_natural_port_sort_key)
            fp_idx = next((i for i, p in enumerate(device_fps) if p.id == fp.id), None)
            if fp_idx is not None and fp_idx + 1 < len(device_fps):
                return [fp, device_fps[fp_idx + 1]]
        except Exception:
            pass
        return [fp]

    # ---- Render: walk through segments, drawing each device/ports/cable ----
    # Track the last-drawn RearPort box for chaining cable connectors
    drawn_as_far = set()
    last_far_rp_box = None   # set when we draw a far-end RearPort
    last_cable_color = None

    for idx, seg in enumerate(segments):
        device = seg['device']
        fp = seg['frontport']
        rp = seg['rearport']
        cable = seg['cable']
        cable_kind = seg.get('cable_kind')

        # Was this segment already partially drawn as the far-end of the
        # previous cable?  If so we already have device + FP + RP on canvas.
        already_drawn = idx in drawn_as_far

        if not already_drawn:
            # --- 0. If not the first segment and not chained from a cable,
            #        there is a virtual hop (same rack/room).  Show nothing
            #        extra — the device boxes sit adjacent. ---

            # --- 1. Draw the device (parent object) box ---
            dev_link, dev_box = draw_device_node(device, 0, width, cursor)
            parent_objects.append(dev_link)
            cursor += dev_box['height']

            # --- 2. Draw near-end FrontPort termination(s) ---
            duplex_fps = _get_duplex_fps(fp, device)
            fp_boxes = []
            port_width_each = width / len(duplex_fps)
            for i, dfp in enumerate(duplex_fps):
                fp_link, fp_box = draw_port_node(dfp, i * port_width_each, port_width_each, cursor)
                terminations.append(fp_link)
                fp_boxes.append(fp_box)
            cursor += fp_boxes[0]['height']

            # --- 2b. Draw near-end RearPort (fan-in) if this segment has one ---
            if rp and cable_kind != 'direct':
                cable_color = _get_cable_color(cable)

                # Fan-in from duplex FrontPorts to single RearPort
                if len(duplex_fps) > 1:
                    fanin_target_y = cursor + _FANOUT_HEIGHT + _FANOUT_LEG_HEIGHT
                    fanin_target = (width / 2 + _OFFSET, fanin_target_y)
                    fan_polys = draw_fanout(fanin_target, fp_boxes, cable_color, going_down=False)
                    connectors.extend(fan_polys)
                    cursor += _FANOUT_HEIGHT + _FANOUT_LEG_HEIGHT

                # Draw near-end RearPort box
                rp_link, rp_box = draw_port_node(rp, 0, width, cursor, radius=5)
                terminations.append(rp_link)
                cursor += rp_box['height']
            else:
                rp_box = None
        else:
            # Already drawn — rp_box comes from previous iteration's far-end
            rp_box = last_far_rp_box

        # --- 3. Draw cable connector to next segment (if cable exists) ---
        if seg['cable'] and idx + 1 < len(segments):
            cable = seg['cable']
            cable_color = _get_cable_color(cable)

            # Where does the cable start from?
            if rp_box:
                cable_start = (rp_box['x'] + rp_box['width'] / 2,
                               rp_box['y'] + rp_box['height'])
            else:
                cable_start = (width / 2, cursor)

            cable_end_y = cursor + _CABLE_HEIGHT
            cable_end = (cable_start[0], cable_end_y)
            connector, connector_labels = draw_cable_connector(cable, cable_start, cable_end)
            connectors.append(connector)
            cable_labels.append(connector_labels)
            cursor += _CABLE_HEIGHT

            # --- 4. Draw far-end: RearPort → FrontPorts → Device ---
            next_seg = segments[idx + 1]
            drawn_as_far.add(idx + 1)

            next_device = next_seg['device']
            next_fp = next_seg['frontport']

            # Far-end RearPort: only resolve for RearPort trunk cables
            far_rp = None
            if cable_kind == 'rear' and seg.get('rearport') is not None:
                try:
                    ct = ContentType.objects.get_for_model(RearPort)
                    for term in CableTermination.objects.filter(cable=cable):
                        if term.termination_type == ct and term.termination_id != seg['rearport'].id:
                            far_rp = RearPort.objects.get(pk=term.termination_id)
                            break
                except Exception:
                    far_rp = next_seg['rearport']

            next_rp_box = None
            if far_rp:
                next_rp_link, next_rp_box = draw_port_node(
                    far_rp, 0, width, cursor, radius=5
                )
                terminations.append(next_rp_link)
                cursor += next_rp_box['height']

            # Far-end FrontPorts with possible fan-out
            next_duplex_fps = _get_duplex_fps(next_fp, next_device)

            if len(next_duplex_fps) > 1 and far_rp:
                cursor += _FANOUT_HEIGHT + _FANOUT_LEG_HEIGHT

            next_fp_boxes = []
            next_port_width = width / len(next_duplex_fps)
            for i, nfp in enumerate(next_duplex_fps):
                nfp_link, nfp_box = draw_port_node(
                    nfp, i * next_port_width, next_port_width, cursor
                )
                terminations.append(nfp_link)
                next_fp_boxes.append(nfp_box)
            cursor += next_fp_boxes[0]['height']

            if len(next_duplex_fps) > 1 and far_rp:
                fanout_start = (next_rp_box['x'] + next_rp_box['width'] / 2,
                                next_rp_box['y'] + next_rp_box['height'])
                fan_polys = draw_fanout(
                    fanout_start, next_fp_boxes, cable_color, going_down=True
                )
                connectors.extend(fan_polys)

            # Far-end device box
            next_dev_link, next_dev_box = draw_device_node(
                next_device, 0, width, cursor
            )
            parent_objects.append(next_dev_link)
            cursor += next_dev_box['height']

            # ── KEY FIX: if the far-end segment ALSO has a cable going
            #    further, we need its near-side RearPort drawn so the next
            #    iteration can chain from it.  We draw that RearPort now
            #    and store rp_box for the next loop pass. ──
            next_rp = next_seg['rearport']
            next_cable = next_seg['cable']
            next_cable_kind = next_seg.get('cable_kind')
            if next_rp and next_cable and next_cable_kind != 'direct' and next_rp.id != (far_rp.id if far_rp else None):
                next_cable_color = _get_cable_color(next_cable)
                # Fan-in from far-end FrontPorts to the outgoing RearPort
                if len(next_duplex_fps) > 1:
                    fanin_y = cursor + _FANOUT_HEIGHT + _FANOUT_LEG_HEIGHT
                    fanin_pt = (width / 2 + _OFFSET, fanin_y)
                    fan_polys = draw_fanout(fanin_pt, next_fp_boxes, next_cable_color, going_down=False)
                    connectors.extend(fan_polys)
                    cursor += _FANOUT_HEIGHT + _FANOUT_LEG_HEIGHT

                out_rp_link, out_rp_box = draw_port_node(next_rp, 0, width, cursor, radius=5)
                terminations.append(out_rp_link)
                cursor += out_rp_box['height']
                last_far_rp_box = out_rp_box
            else:
                last_far_rp_box = next_fp_boxes[0] if next_cable_kind == 'direct' and next_fp_boxes else next_rp_box
        else:
            last_far_rp_box = None

    # ---- Assemble the final SVG document ----
    dwg = svgwrite.Drawing(
        size=(width, cursor + 2),
        profile='full',
    )
    dwg.attribs['viewBox'] = f'0 0 {width} {cursor + 2}'

    # Embed CSS in <defs>
    dwg.defs.add(dwg.style(_TRACE_CSS))

    cable_label_elements = [draw_cable_label(label_data) for label_data in cable_labels]

    # Add elements in draw order: connectors (behind), then parent objects,
    # then terminations, then cable labels (always on top so text is never
    # hidden behind device or port boxes)
    for elem in connectors + parent_objects + terminations + cable_label_elements:
        dwg.add(elem)

    return dwg.tostring()


_SAFE_SVG_TAGS = {
    "svg", "defs", "style", "g", "a", "rect", "line", "polyline", "polygon",
    "path", "circle", "ellipse", "text", "tspan", "title", "desc",
}
_SAFE_URL_PREFIXES = ("#", "/", "http://", "https://")
_UNSAFE_CSS_RE = re.compile(r"(@import|expression\s*\(|javascript:|vbscript:|url\s*\()", re.IGNORECASE)


def sanitize_svg(svg_markup):
    """
    Sanitize stored SVG XML before rendering inline in HTML templates.

    Strips non-allowlisted elements (e.g. ``<script>``, ``<foreignObject>``),
    removes ``on*`` event attributes, blocks ``javascript:`` / ``data:`` URLs,
    and strips unsafe CSS directives from ``<style>`` blocks.
    """
    if not svg_markup or not isinstance(svg_markup, str):
        return ""

    # Register standard SVG/XLink namespaces so serialized XML stays clean
    ET.register_namespace("", "http://www.w3.org/2000/svg")
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")

    try:
        root = ET.fromstring(svg_markup.strip())
    except ET.ParseError:
        logger.warning("Stored SVG data failed XML parsing during sanitization")
        return ""

    def _local_name(tag):
        return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""

    if _local_name(root.tag) != "svg":
        return ""

    def _clean_element(elem):
        # Remove disallowed attributes
        for attr in list(elem.attrib.keys()):
            local_attr = _local_name(attr)
            val = (elem.attrib.get(attr) or "").strip()
            if local_attr.startswith("on"):
                del elem.attrib[attr]
                continue
            if local_attr == "href":
                if val and not val.lower().startswith(_SAFE_URL_PREFIXES):
                    del elem.attrib[attr]
                continue
            if local_attr == "style" and _UNSAFE_CSS_RE.search(val):
                del elem.attrib[attr]

        if _local_name(elem.tag) == "style" and elem.text:
            elem.text = _UNSAFE_CSS_RE.sub("", elem.text)

        # Recursively filter children
        for child in list(elem):
            if _local_name(child.tag) not in _SAFE_SVG_TAGS:
                elem.remove(child)
            else:
                _clean_element(child)

    _clean_element(root)
    return ET.tostring(root, encoding="unicode")


def assign_cable_termination(port, cable, cable_end, user=None):
    """
    Assign a cable termination to a port.

    In NetBox >=4.5 the CableTermination endpoint is read-only and
    terminations are managed through the Cable/port models directly.
    We set the cable on the port and save; the explicit
    CableTermination.update_or_create is kept as a fallback for
    older NetBox versions but is wrapped in a try/except so it
    degrades gracefully on 4.5+.
    """
    try:
        port.cable = cable
        port.cable_end = cable_end
        if getattr(port, "mark_connected", False):
            port.mark_connected = False
        if user and not user.is_anonymous:
            port._user = user
        port.full_clean()
        port.save()

        # Fallback: explicitly ensure CableTermination exists (NetBox <4.5).
        # On 4.5+ port.save() already handles this; if the ORM model becomes
        # restricted we simply log and continue.
        try:
            ct = ContentType.objects.get_for_model(port)
            CableTermination.objects.update_or_create(
                termination_id=port.id, termination_type=ct, defaults={"cable": cable, "cable_end": cable_end}
            )
        except Exception as ct_err:
            logger.debug(f"CableTermination sync skipped (likely NetBox 4.5+): {ct_err}")

        return {"success": True}
    except Exception as e:
        logger.error(f"Error in assign_cable_termination: {e}")
        return {"success": False, "error": str(e)}


def get_cable_port(port_id, prefer_interface=False):
    models = (Interface, FrontPort) if prefer_interface else (FrontPort, Interface)
    for model in models:
        try:
            return model.objects.get(pk=port_id)
        except model.DoesNotExist:
            continue
    logger.error(f"Port id {port_id} not found as FrontPort or Interface.")
    return None


def _port_model_name(port):
    return getattr(getattr(port, '_meta', None), 'model_name', None)


def _same_port(port_a, port_b):
    return _port_model_name(port_a) == _port_model_name(port_b) and str(port_a.id) == str(port_b.id)


def _port_existing_cable(port):
    return getattr(port, "cable", None)


def _port_display_name(port):
    return f"{port.device.name}/{port.name}" if getattr(port, "device", None) else str(port)


def _existing_cable_if_all_same(ports):
    cables = [_port_existing_cable(port) for port in ports]
    cables = [cable for cable in cables if cable is not None]
    if len(cables) == len(ports) and len({cable.id for cable in cables}) == 1:
        return cables[0]
    return None


def _validate_ports_available_for_new_cable(ports):
    existing_cable = _existing_cable_if_all_same(ports)
    if existing_cable:
        return {"success": True, "existing_cable": existing_cable}

    occupied = []
    for port in ports:
        cable = _port_existing_cable(port)
        if cable is not None:
            occupied.append(f"{_port_display_name(port)} already has cable {cable}")
        elif getattr(port, "mark_connected", False):
            occupied.append(f"{_port_display_name(port)} is marked connected")

    if occupied:
        return {"success": False, "error": "; ".join(occupied)}

    return {"success": True, "existing_cable": None}


def _ports_connected_via_rear_trunk(port_a, port_b):
    """
    Return True if ``port_a`` and ``port_b`` are FrontPorts whose mapped
    RearPorts are already physically joined by a RearPort trunk cable at a
    matching position.

    Such hops represent existing backbone cabling and must NOT have a new
    FrontPort-to-FrontPort patch cable created across them.
    """
    if not isinstance(port_a, FrontPort) or not isinstance(port_b, FrontPort):
        return False
    rp_a_id, pos_a = get_front_port_rear_mapping(port_a)
    rp_b_id, pos_b = get_front_port_rear_mapping(port_b)
    if not rp_a_id or not rp_b_id or pos_a is None or pos_b is None or pos_a != pos_b:
        return False
    try:
        rp_cables = dict(
            RearPort.objects.filter(id__in=[rp_a_id, rp_b_id], cable__isnull=False)
            .values_list("id", "cable_id")
        )
        cable_a = rp_cables.get(rp_a_id)
        cable_b = rp_cables.get(rp_b_id)
        return bool(cable_a and cable_b and cable_a == cable_b)
    except Exception:
        return False


def _validate_odf_patch_allowed(port_a, port_b):
    """
    Validate that a new FrontPort/Interface patch cable involving an ODF is
    physically allowed (same location OR connectable via rack/room/tags).
    """
    dev_a = getattr(port_a, "device", None)
    dev_b = getattr(port_b, "device", None)
    if not dev_a or not dev_b:
        return {"success": True}

    role_a = getattr(getattr(dev_a, "role", None), "slug", "")
    role_b = getattr(getattr(dev_b, "role", None), "slug", "")
    if role_a != "odf" and role_b != "odf":
        return {"success": True}

    if _are_devices_virtually_connectable(dev_a, dev_b):
        return {"success": True}

    if not dev_a.location or not dev_b.location:
        err = (
            f"Invalid connection: Endpoints involving an ODF must share a location, rack, room, or tag. "
            f"{dev_a.name} (location: {dev_a.location}) vs {dev_b.name} (location: {dev_b.location})"
        )
    else:
        err = (
            f"Invalid connection: Endpoints involving an ODF must be at the same location or connectable. "
            f"{dev_a.name} ({dev_a.location}) vs {dev_b.name} ({dev_b.location})"
        )
    logger.error(err)
    return {"success": False, "error": err}


def _apply_valid_extra_fields(cable, extra_fields):
    """Set only real model fields from ``extra_fields`` on ``cable``."""
    if not extra_fields:
        return
    try:
        valid_fields = {f.name for f in Cable._meta.get_fields()}
    except Exception:
        valid_fields = None
    for key, value in extra_fields.items():
        if valid_fields is None or key in valid_fields:
            setattr(cable, key, value)
        else:
            logger.debug(f"Skipping non-model Cable attribute in extra_fields: {key}")


def _create_cable_atomic(ports_a, ports_b, fiber_type, label, description, extra_fields=None, user=None):
    """
    Atomically create a NetBox Cable linking ``ports_a`` (side A) and ``ports_b``
    (side B) using NetBox 3.3+/4.x's native ``a_terminations``/``b_terminations``
    API when available, with a safe transactional fallback for older versions.
    """
    with transaction.atomic():
        # NetBox 3.3+ / 4.x+: assign a_terminations & b_terminations directly
        # so full_clean() and CablePath tracing run properly.
        use_multi_term_api = hasattr(Cable, "a_terminations") and hasattr(Cable, "b_terminations")

        if use_multi_term_api:
            cable = Cable(
                type=fiber_type,
                label=label,
                description=description,
                a_terminations=list(ports_a),
                b_terminations=list(ports_b),
            )
            _apply_valid_extra_fields(cable, extra_fields)
            if user and not getattr(user, "is_anonymous", True):
                cable._user = user
            cable.full_clean()
            cable.save()
            cable.refresh_from_db()
            return cable

        # Legacy NetBox <3.3 fallback
        cable = Cable.objects.create(type=fiber_type)
        if user and not getattr(user, "is_anonymous", True):
            cable._user = user

        for port_a in ports_a:
            a_result = assign_cable_termination(port_a, cable, "A", user=user) or {
                "success": False,
                "error": "assign_cable_termination returned None for termination A",
            }
            if not a_result.get("success"):
                raise ValueError(f"Failed assigning termination A for port {port_a.name}: {a_result.get('error')}")

        for port_b in ports_b:
            b_result = assign_cable_termination(port_b, cable, "B", user=user) or {
                "success": False,
                "error": "assign_cable_termination returned None for termination B",
            }
            if not b_result.get("success"):
                raise ValueError(f"Failed assigning termination B for port {port_b.name}: {b_result.get('error')}")

        cable.label = label
        cable.description = description
        _apply_valid_extra_fields(cable, extra_fields)
        cable.save()
        cable.refresh_from_db()
        return cable


def create_multi_port_cable(ports_a, ports_b, fiber_type, extra_fields=None, user=None):
    """
    Create a single cable connecting multiple ports on each side.

    This is used for duplex connections where one cable connects multiple adjacent ports.

    Args:
        ports_a (list): List of ports on device A (termination A side)
        ports_b (list): List of ports on device B (termination B side)
        fiber_type (str): Fiber type ('smf' or 'mmf')
        extra_fields (dict): Additional fields to set on the cable
        user: User creating the cable

    Returns:
        dict: Result indicating success/failure and created cable ID
    """
    if not ports_a or not ports_b:
        err = "Invalid ports: ports_a or ports_b is empty."
        logger.error(err)
        return {"success": False, "error": err}

    availability = _validate_ports_available_for_new_cable(ports_a + ports_b)
    if not availability.get("success"):
        msg = availability.get("error", "One or more ports are already occupied.")
        logger.debug(msg)
        return {"success": False, "error": msg}
    existing_cable = availability.get("existing_cable")
    if existing_cable:
        msg = f"Skipping cable creation: ports are already connected by cable {existing_cable}."
        logger.debug(msg)
        return {"success": True, "message": msg, "cable_id": existing_cable.pk}

    # Validate ODF physical connectability / location constraints (matching single-port creation)
    patch_check = _validate_odf_patch_allowed(ports_a[0], ports_b[0])
    if not patch_check.get("success"):
        return patch_check

    # Ensure fiber_type is not empty
    if not fiber_type:
        fiber_type = "smf"
        logger.warning(f"No fiber type specified, defaulting to {fiber_type}")

    try:
        site_name = ports_a[0].device.site.name if ports_a[0].device.site else "NOSITE"
        site_prefix = site_name.replace(" ", "-").replace("_", "-").upper()[:8]

        if len(ports_a) == 1 and len(ports_b) == 1:
            label = f"{site_prefix}-{ports_a[0].device.name}/{ports_a[0].name} - {ports_b[0].device.name}/{ports_b[0].name}"
        else:
            ports_a_names = [p.name for p in ports_a]
            ports_b_names = [p.name for p in ports_b]
            label = f"{site_prefix}-{ports_a[0].device.name}/{'-'.join(ports_a_names)} - {ports_b[0].device.name}/{'-'.join(ports_b_names)}"

        if len(ports_a) > 1 or len(ports_b) > 1:
            description = (
                f"Duplex cable between {ports_a[0].device.name} "
                f"({', '.join(p.name for p in ports_a)}) and "
                f"{ports_b[0].device.name} ({', '.join(p.name for p in ports_b)})."
            )
        else:
            description = (
                f"Cable between {ports_a[0].device.name} ({ports_a[0].name}) and "
                f"{ports_b[0].device.name} ({ports_b[0].name})."
            )

        label = label[:100]
        description = description[:200]

        cable = _create_cable_atomic(
            ports_a, ports_b, fiber_type, label, description, extra_fields=extra_fields, user=user
        )

        logger.debug(f"Created multi-port cable {cable.id} with label '{label}'")
        return {
            "success": True,
            "cable_id": cable.id,
            "message": f"Created multi-port cable with {len(ports_a)} ports on side A and {len(ports_b)} ports on side B",
        }

    except Exception as e:
        logger.error(f"Error creating multi-port cable: {e}")
        return {"success": False, "error": str(e)}


def create_cable_between_ports(
    port_a_id,
    port_b_id,
    fiber_type,
    extra_fields=None,
    user=None,
    prefer_a_interface=False,
    prefer_b_interface=False,
):
    port_a = get_cable_port(port_a_id, prefer_interface=prefer_a_interface)
    port_b = get_cable_port(port_b_id, prefer_interface=prefer_b_interface)

    if port_a is None or port_b is None:
        err = f"Invalid port: port_a_id={port_a_id} or port_b_id={port_b_id} not found."
        logger.error(err)
        return {"success": False, "error": err}

    # Skip self-connection.
    if _same_port(port_a, port_b):
        msg = f"Skipping cable creation: cannot connect port {port_a.id} to itself."
        logger.debug(msg)
        return {"success": True, "message": msg}

    availability = _validate_ports_available_for_new_cable([port_a, port_b])
    if not availability.get("success"):
        msg = availability.get("error", "One or both ports are already occupied.")
        logger.debug(msg)
        return {"success": False, "error": msg}
    existing_cable = availability.get("existing_cable")
    if existing_cable:
        msg = f"Skipping cable creation: ports are already connected by cable {existing_cable}."
        logger.debug(msg)
        return {"success": True, "message": msg, "cable_id": existing_cable.pk}

    # Ensure fiber_type is not empty
    if not fiber_type:
        fiber_type = "smf"
        logger.warning(f"No fiber type specified, defaulting to {fiber_type}")

    patch_check = _validate_odf_patch_allowed(port_a, port_b)
    if not patch_check.get("success"):
        return patch_check

    try:
        site_name = port_a.device.site.name if port_a.device.site else "NOSITE"
        site_prefix = site_name.replace(" ", "-").replace("_", "-").upper()[:8]
        label = f"{site_prefix}-{port_a.device.name}/{port_a.name} - {port_b.device.name}/{port_b.name}"[:100]
        description = (
            f"Cable between {port_a.device.name} ({port_a.name}) and {port_b.device.name} ({port_b.name})."
        )[:200]

        cable = _create_cable_atomic(
            [port_a], [port_b], fiber_type, label, description, extra_fields=extra_fields, user=user
        )

    except Exception as e:
        logger.error(f"Error creating cable: {e}")
        return {"success": False, "error": str(e)}

    logger.debug(f"Created cable linking ports {port_a.id} and {port_b.id} of type {fiber_type} with label '{label}'")
    return {
        "success": True,
        "message": f"Cable created linking ports {port_a.id} and {port_b.id} with label '{label}'",
        "cable_id": cable.pk,
    }


def create_duplex_cables_between_ports(
    port_a_id,
    port_b_id,
    fiber_type,
    strand_count=2,
    extra_fields=None,
    user=None,
    prefer_a_interface=False,
    prefer_b_interface=False,
):
    """
    Create cables between ports with support for duplex (2-strand) connections.
    
    For duplex connections (strand_count=2), this creates one cable that uses multiple ports:
    - Single cable connecting: port_a+port_a+1 <-> port_b+port_b+1 (adjacent ports)
    
    For simplex connections (strand_count=1), creates a single cable with one port each side.
    
    Args:
        port_a_id (int): ID of the first port on device A
        port_b_id (int): ID of the first port on device B  
        fiber_type (str): Fiber type ('smf' or 'mmf')
        strand_count (int): Number of strands (1 for simplex, 2 for duplex)
        extra_fields (dict): Additional fields to set on cables
        user: User creating the cables
        
    Returns:
        dict: Result indicating success/failure and created cable IDs
    """
    if strand_count == 1:
        # Simplex - single cable
        return create_cable_between_ports(
            port_a_id,
            port_b_id,
            fiber_type,
            extra_fields,
            user,
            prefer_a_interface=prefer_a_interface,
            prefer_b_interface=prefer_b_interface,
        )
    
    elif strand_count == 2:
        # Duplex - one cable connecting multiple ports
        
        # Get the base ports
        port_a = get_cable_port(port_a_id, prefer_interface=prefer_a_interface)
        port_b = get_cable_port(port_b_id, prefer_interface=prefer_b_interface)
        
        if port_a is None or port_b is None:
            err = f"Invalid ports: port_a_id={port_a_id} or port_b_id={port_b_id} not found."
            logger.error(err)
            return {"success": False, "error": err}

        if _same_port(port_a, port_b):
            msg = f"Skipping cable creation: cannot connect port {port_a.id} to itself."
            logger.debug(msg)
            return {"success": True, "message": msg}

        if not isinstance(port_a, FrontPort) or not isinstance(port_b, FrontPort):
            return create_cable_between_ports(
                port_a_id,
                port_b_id,
                fiber_type,
                extra_fields,
                user,
                prefer_a_interface=prefer_a_interface,
                prefer_b_interface=prefer_b_interface,
            )
        
        # Find adjacent ports on both devices using natural port ordering
        try:
            device_a_ports = sorted(FrontPort.objects.filter(device=port_a.device), key=_natural_port_sort_key)
            device_b_ports = sorted(FrontPort.objects.filter(device=port_b.device), key=_natural_port_sort_key)
            
            # Find the index of our base ports
            port_a_index = None
            port_b_index = None
            
            for i, p in enumerate(device_a_ports):
                if p.id == port_a.id:
                    port_a_index = i
                    break
                    
            for i, p in enumerate(device_b_ports):
                if p.id == port_b.id:
                    port_b_index = i
                    break
            
            if port_a_index is None or port_b_index is None:
                return {"success": False, "error": "Could not find port indices for duplex connection"}
            
            # Get the ports for duplex connection
            ports_a = [device_a_ports[port_a_index]]
            ports_b = [device_b_ports[port_b_index]]
            
            # Add the second port if adjacent ports exist
            if (port_a_index + 1 < len(device_a_ports) and 
                port_b_index + 1 < len(device_b_ports)):
                ports_a.append(device_a_ports[port_a_index + 1])
                ports_b.append(device_b_ports[port_b_index + 1])
            else:
                logger.warning(f"Adjacent ports not available for duplex connection between {port_a.device.name} and {port_b.device.name}")
                # Fall back to single cable if adjacent ports not available
                return create_cable_between_ports(
                    port_a_id,
                    port_b_id,
                    fiber_type,
                    extra_fields,
                    user,
                    prefer_a_interface=prefer_a_interface,
                    prefer_b_interface=prefer_b_interface,
                )
            
            # Create a single cable for duplex connection
            return create_multi_port_cable(ports_a, ports_b, fiber_type, extra_fields, user)
                
        except Exception as e:
            logger.error(f"Error creating duplex cable: {e}")
            return {"success": False, "error": str(e)}
    
    else:
        return {"success": False, "error": f"Unsupported strand count: {strand_count}. Use 1 or 2."}


def save_fiber_path(path_ids, fiber_type, strand_count=2, user=None, base_url=""):
    from dcim.models import FrontPort, Device, Cable

    if not path_ids or len(path_ids) < 2:
        logger.error("Invalid path for saving cables.")
        return {"success": False, "error": "Path must contain at least two ports."}

    # Ensure fiber_type is not empty
    if not fiber_type:
        fiber_type = "smf"  # Default to single-mode fiber
        logger.warning(f"No fiber type specified for path, defaulting to {fiber_type}")

    # Get source and destination devices first to include site info in request ID
    try:
        first_port = FrontPort.objects.get(pk=path_ids[0])
        last_port = FrontPort.objects.get(pk=path_ids[-1])
        source_device = first_port.device
        destination_device = last_port.device

        # Create a request ID with site name prefix (e.g., "SITE-A-F3A2B1")
        site_name = source_device.site.name if source_device.site else "NOSITE"
        # Use first 8 characters of site name, convert to uppercase, replace spaces/underscores with hyphens
        site_prefix = site_name.replace(" ", "-").replace("_", "-").upper()[:8]
        random_suffix = str(uuid.uuid4())[:6].upper()
        request_id = f"{site_prefix}-{random_suffix}"

        # Generate SVG visualization for the path
        svg_data = None
        try:
            valid_ports = []
            for port_id in path_ids:
                try:
                    port = FrontPort.objects.get(pk=port_id)
                    valid_ports.append(port)
                except FrontPort.DoesNotExist:
                    logger.warning(f"FrontPort {port_id} does not exist, skipping from SVG visualization")
                    continue

            if valid_ports:
                svg_data = generate_fiber_path_svg(valid_ports, strand_count, base_url=base_url)
                logger.debug(f"Generated SVG data for path {request_id} with {len(valid_ports)} valid ports")
            else:
                logger.warning(f"No valid ports found for SVG generation in path {request_id}")

        except Exception as svg_error:
            logger.warning(f"Could not generate SVG for path {request_id}: {svg_error}")

    except Exception as e:
        logger.error(f"Error preparing path data: {e}")
        return {"success": False, "error": str(e)}

    results = []
    created_cables = []
    skipped_trunk_hops = 0

    # Create all the patch cables (skipping hops already linked by RearPort trunks)
    has_errors = False

    for i in range(len(path_ids) - 1):
        port_a_id = path_ids[i]
        port_b_id = path_ids[i + 1]

        try:
            # Skip if ports are the same
            if str(port_a_id) == str(port_b_id):
                logger.warning(f"Skipping connection: ports {port_a_id} and {port_b_id} are the same")
                continue

            port_a = FrontPort.objects.get(pk=port_a_id)
            port_b = FrontPort.objects.get(pk=port_b_id)

            # Skip if ports are on the same device (self-connection)
            if port_a.device.id == port_b.device.id:
                logger.warning(
                    f"Skipping connection: ports {port_a.name} and {port_b.name} are on the same device {port_a.device.name}"
                )
                continue

            # Skip hops already connected via an existing RearPort backbone trunk
            if _ports_connected_via_rear_trunk(port_a, port_b):
                skipped_trunk_hops += 1
                logger.debug(
                    f"Skipping RearPort trunk hop {port_a.device.name}/{port_a.name} -> "
                    f"{port_b.device.name}/{port_b.name} (already connected via rear cable)"
                )
                continue

            result = create_duplex_cables_between_ports(
                port_a_id, port_b_id, fiber_type, strand_count, user=user
            )

            if result.get("success"):
                cable_ids = result.get("cable_ids", [result.get("cable_id")]) if result.get("cable_id") else result.get("cable_ids", [])

                for cable_id in cable_ids:
                    if cable_id:
                        try:
                            cable = Cable.objects.get(pk=cable_id)
                            created_cables.append(cable)
                        except Exception as e:
                            logger.error(f"Error loading created cable {cable_id}: {e}")
            else:
                has_errors = True

            results.append(result)
        except Exception as e:
            has_errors = True
            logger.error(f"Error processing port {port_a_id} to {port_b_id}: {e}")
            results.append({"success": False, "error": str(e)})

    # Apply custom field metadata to all created cables with contiguous segment ordering
    for seg_idx, cable in enumerate(created_cables):
        try:
            if hasattr(cable, "custom_field_data"):
                custom_field_data = cable.custom_field_data or {}
                custom_field_data["fiber_path_request_id"] = request_id
                custom_field_data["fiber_path_segment_order"] = seg_idx
                custom_field_data["fiber_path_length"] = len(created_cables)
                custom_field_data["fiber_path_strand_count"] = strand_count
                custom_field_data["fiber_path_svg_data"] = svg_data or ""
                if user and not getattr(user, "is_anonymous", True):
                    custom_field_data["fiber_path_created_by_user"] = getattr(user, "username", str(user))
                custom_field_data["fiber_path_source_device"] = source_device.name if source_device else "Unknown"
                custom_field_data["fiber_path_dest_device"] = destination_device.name if destination_device else "Unknown"

                cable.custom_field_data = custom_field_data
                cable.save()
        except Exception as cf_error:
            logger.warning(f"Could not set custom fields on cable {cable.id}: {cf_error}")

    if len(created_cables) > 0:
        if has_errors:
            return {
                "partial_success": True,
                "success": False,
                "request_id": request_id,
                "error": "Some connections could not be created due to location constraints or other issues.",
            }
        return {"success": True, "message": f"All valid cables created successfully with request ID: {request_id}"}
    else:
        errors = [r["error"] for r in results if not r.get("success") and r.get("error")]
        if not errors and skipped_trunk_hops > 0:
            return {
                "success": False,
                "error": (
                    "All ODF-to-ODF hops in this path are already linked by existing RearPort trunk cables, "
                    "so no new patch cables were needed. Select connected source/destination switch ports to "
                    "create end-device patch cables."
                ),
            }
        return {"success": False, "error": "; ".join(errors) if errors else "No valid connections could be made."}


def save_full_fiber_path(source_device_port_id, fiber_path_ids, destination_device_port_id, fiber_type):
    """
    Save the complete fiber path by first connecting the selected source device port
    (non‑ODF) to the first ODF port in the fiber path, then wiring the fiber path (ODF‑to‑ODF)
    and finally connecting the last ODF port to the selected destination device port.

    Parameters:
       source_device_port_id (int): FrontPort ID on the source (non‑ODF) device.
       fiber_path_ids (list[int]): List of FrontPort IDs forming the fiber path (ODF ports).
       destination_device_port_id (int): FrontPort ID on the destination (non‑ODF) device.
       fiber_type (str): Fiber type string (e.g. 'smf' or 'mmf').

    Returns:
       dict: Overall result indicating success or the aggregated error.
    """
    results = []

    # 1. Cable between source device and first ODF port of fiber path
    r = create_cable_between_ports(source_device_port_id, fiber_path_ids[0], fiber_type)
    results.append(r)

    # 2. Cables for the fiber path between ODF ports
    for i in range(len(fiber_path_ids) - 1):
        r = create_cable_between_ports(fiber_path_ids[i], fiber_path_ids[i + 1], fiber_type)
        results.append(r)

    # 3. Cable between last ODF port and destination device
    r = create_cable_between_ports(fiber_path_ids[-1], destination_device_port_id, fiber_type)
    results.append(r)

    # Aggregate results
    if all(r["success"] for r in results):
        return {"success": True, "message": "Full fiber path saved successfully."}
    else:
        errors = [r["error"] for r in results if not r["success"]]
        return {"success": False, "error": "; ".join(errors)}


def save_full_fiber_path_with_connectors(
    source_device_port_id,
    source_connecting_port_id,
    fiber_path_ids,
    destination_connecting_port_id,
    destination_device_port_id,
    fiber_type,
    strand_count=2,
    user=None,
    base_url="",
):
    """
    Save the complete fiber path with connector devices:
      1. Cable between source device port and source connecting device port.
      2. Cable from source connecting device port to the first ODF port of the fiber path.
      3. Cables along the fiber path (ODF-to-ODF).
      4. Cable from the last ODF port to destination connecting device port.
      5. Cable from destination connecting device port to destination device port.
    """
    results = []
    created_cables = 0
    created_cable_ids = []  # Track all created cable IDs for tagging
    has_errors = False

    # Get source device information for site-based request ID
    try:
        source_port = (
            get_cable_port(source_device_port_id, prefer_interface=True)
            if source_device_port_id
            else get_cable_port(source_connecting_port_id)
        )
        if not source_port:
            raise ValueError("Could not resolve source port")
        source_device = source_port.device
        site_name = source_device.site.name if source_device.site else "NOSITE"
        # Use first 8 characters of site name, convert to uppercase, replace spaces/underscores with hyphens
        site_prefix = site_name.replace(" ", "-").replace("_", "-").upper()[:8]
        random_suffix = str(uuid.uuid4())[:6].upper()
        request_id = f"{site_prefix}-{random_suffix}"
    except Exception as e:
        logger.warning(f"Could not determine site for request ID: {e}")
        request_id = str(uuid.uuid4())[:8].upper()
    
    # Generate SVG after cables are created so selected source/destination
    # endpoints and their new cables are included in the saved diagram.
    svg_data = None

    # Pre-flight: verify switch endpoint ports are free before creating any cables.
    # These are the ports chosen by the user; they must not already be occupied.
    for _ep_id, _label in [
        (source_device_port_id, "source"),
        (destination_device_port_id, "destination"),
    ]:
        if not _ep_id:
            continue
        _ep_port = get_cable_port(_ep_id, prefer_interface=True)
        if _ep_port:
            _existing = _port_existing_cable(_ep_port)
            if _existing:
                err = (
                    f"Cannot save path: {_label} port {_port_display_name(_ep_port)} "
                    f"is already connected to cable {_existing}."
                )
                logger.error(err)
                return {"success": False, "error": err}
            if getattr(_ep_port, "mark_connected", False):
                err = (
                    f"Cannot save path: {_label} port {_port_display_name(_ep_port)} "
                    f"is marked connected."
                )
                logger.error(err)
                return {"success": False, "error": err}

    # 1. Cable between source device port and source connecting port.
    if source_device_port_id and source_connecting_port_id:
        r = create_duplex_cables_between_ports(
            source_device_port_id,
            source_connecting_port_id,
            fiber_type,
            strand_count,
            user=user,
            prefer_a_interface=True,
        )
        results.append(r)
        if r.get("success"):
            cable_ids = r.get("cable_ids", [r.get("cable_id")]) if r.get("cable_id") else r.get("cable_ids", [])
            created_cables += len([cid for cid in cable_ids if cid])
        else:
            has_errors = True

    # 2. Cable between source connecting port and first ODF port of fiber path.
    if source_connecting_port_id and fiber_path_ids:
        r = create_duplex_cables_between_ports(
            source_connecting_port_id,
            fiber_path_ids[0],
            fiber_type,
            strand_count,
            user=user,
        )
        results.append(r)
        if r.get("success"):
            cable_ids = r.get("cable_ids", [r.get("cable_id")]) if r.get("cable_id") else r.get("cable_ids", [])
            created_cables += len([cid for cid in cable_ids if cid])
        else:
            has_errors = True

    # 3. Cables along the fiber path (ODF-to-ODF), skipping RearPort backbone trunk hops.
    for i in range(len(fiber_path_ids) - 1):
        port_a_id = fiber_path_ids[i]
        port_b_id = fiber_path_ids[i + 1]

        # Skip if the same port
        if str(port_a_id) == str(port_b_id):
            continue

        port_a_obj = get_cable_port(port_a_id)
        port_b_obj = get_cable_port(port_b_id)
        if port_a_obj and port_b_obj and _ports_connected_via_rear_trunk(port_a_obj, port_b_obj):
            logger.debug(
                f"Skipping RearPort trunk hop {_port_display_name(port_a_obj)} -> "
                f"{_port_display_name(port_b_obj)} (already linked via rear cable)"
            )
            continue

        r = create_duplex_cables_between_ports(
            port_a_id, port_b_id, fiber_type, strand_count, user=user
        )
        results.append(r)
        if r.get("success"):
            cable_ids = r.get("cable_ids", [r.get("cable_id")]) if r.get("cable_id") else r.get("cable_ids", [])
            created_cables += len([cid for cid in cable_ids if cid])
        else:
            has_errors = True

    # 4. Cable between last ODF port and destination connecting port.
    if destination_connecting_port_id and fiber_path_ids:
        r = create_duplex_cables_between_ports(
            fiber_path_ids[-1],
            destination_connecting_port_id,
            fiber_type,
            strand_count,
            user=user,
        )
        results.append(r)
        if r.get("success"):
            cable_ids = r.get("cable_ids", [r.get("cable_id")]) if r.get("cable_id") else r.get("cable_ids", [])
            created_cables += len([cid for cid in cable_ids if cid])
        else:
            has_errors = True

    # 5. Cable between destination connecting port and destination device port.
    if destination_connecting_port_id and destination_device_port_id:
        r = create_duplex_cables_between_ports(
            destination_connecting_port_id,
            destination_device_port_id,
            fiber_type,
            strand_count,
            user=user,
            prefer_b_interface=True,
        )
        results.append(r)
        if r.get("success"):
            cable_ids = r.get("cable_ids", [r.get("cable_id")]) if r.get("cable_id") else r.get("cable_ids", [])
            created_cables += len([cid for cid in cable_ids if cid])
        else:
            has_errors = True

    # Aggregate results and apply tags
    if created_cables > 0:
        # Collect all cable IDs from successful results and apply custom fields
        all_cable_ids = []
        for result in results:
            if result.get("success"):
                cable_ids = result.get("cable_ids", [result.get("cable_id")]) if result.get("cable_id") else result.get("cable_ids", [])
                all_cable_ids.extend([cid for cid in cable_ids if cid])

        def _device_name_for_port_id(port_id, prefer_interface=False):
            if not port_id:
                return None
            port = get_cable_port(port_id, prefer_interface=prefer_interface)
            return port.device.name if port and port.device else None

        source_device_name = (
            _device_name_for_port_id(source_device_port_id, prefer_interface=True)
            or _device_name_for_port_id(source_connecting_port_id)
            or "Unknown"
        )
        destination_device_name = (
            _device_name_for_port_id(destination_device_port_id, prefer_interface=True)
            or _device_name_for_port_id(destination_connecting_port_id)
            or "Unknown"
        )
        created_by_user = getattr(user, "username", str(user)) if user and not getattr(user, "is_anonymous", True) else None

        def _port_for_saved_svg(port_id, prefer_interface=False):
            if not port_id:
                return None
            port = get_cable_port(port_id, prefer_interface=prefer_interface)
            if port:
                try:
                    port.refresh_from_db()
                except Exception:
                    pass
            return port

        try:
            svg_ports = []
            source_svg_port = _port_for_saved_svg(source_device_port_id, prefer_interface=True)
            if source_svg_port:
                svg_ports.append(source_svg_port)

            for port_id in fiber_path_ids:
                port = _port_for_saved_svg(port_id)
                if port and not any(
                    getattr(existing, 'id', None) == getattr(port, 'id', None)
                    and getattr(getattr(existing, '_meta', None), 'model_name', None) == getattr(getattr(port, '_meta', None), 'model_name', None)
                    for existing in svg_ports[-1:]
                ):
                    svg_ports.append(port)

            destination_svg_port = _port_for_saved_svg(destination_device_port_id, prefer_interface=True)
            if destination_svg_port and not any(
                getattr(existing, 'id', None) == getattr(destination_svg_port, 'id', None)
                and getattr(getattr(existing, '_meta', None), 'model_name', None) == getattr(getattr(destination_svg_port, '_meta', None), 'model_name', None)
                for existing in svg_ports[-1:]
            ):
                svg_ports.append(destination_svg_port)

            if svg_ports:
                svg_data = generate_fiber_path_svg(svg_ports, strand_count, base_url=base_url)
                logger.debug(f"Generated saved SVG for complete path {request_id} with {len(svg_ports)} ports")
        except Exception as e:
            logger.warning(f"Could not generate saved SVG for complete path: {e}")
        
        # Apply custom fields to all created cables
        if all_cable_ids:
            from dcim.models import Cable
            segment_order = 0
            for cable_id in all_cable_ids:
                try:
                    cable = Cable.objects.get(pk=cable_id)
                    
                    # Add custom fields if available
                    try:
                        if hasattr(cable, "custom_field_data"):
                            custom_field_data = cable.custom_field_data or {}
                            custom_field_data["fiber_path_request_id"] = request_id
                            custom_field_data["fiber_path_segment_order"] = segment_order
                            custom_field_data["fiber_path_length"] = len(all_cable_ids)
                            custom_field_data["fiber_path_strand_count"] = strand_count
                            # Store SVG data even if None, so we know it was processed
                            custom_field_data["fiber_path_svg_data"] = svg_data or ""
                            custom_field_data["fiber_path_source_device"] = source_device_name
                            custom_field_data["fiber_path_dest_device"] = destination_device_name
                            if created_by_user:
                                custom_field_data["fiber_path_created_by_user"] = created_by_user
                            
                            cable.custom_field_data = custom_field_data
                            cable.save()
                            logger.debug(f"Added custom fields to cable {cable.id}")
                            segment_order += 1
                    except Exception as cf_error:
                        logger.warning(f"Could not set custom fields on cable {cable_id}: {cf_error}")
                        
                except Exception as e:
                    logger.error(f"Error updating cable {cable_id}: {e}")
        
        if has_errors:
            return {
                "partial_success": True,
                "success": False,
                "request_id": request_id,
                "error": "Some connections could not be created due to location constraints or other issues.",
            }
        return {
            "success": True,
            "message": f"Full fiber path with connectors saved successfully with request ID: {request_id}",
        }
    else:
        errors = [r["error"] for r in results if not r.get("success")]
        return {"success": False, "error": "; ".join(errors) if errors else "No valid connections could be made."}
