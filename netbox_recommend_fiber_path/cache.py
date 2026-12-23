"""
Device-graph caching for the Recommend Fiber Path plugin.

The expensive part of pathfinding is building the ODF device graph
(scanning all ODFs, RearPorts, computing same-rack/room/tag virtual
connections).  The actual BFS is fast.

This module caches the adjacency dict ``{device_id: set(neighbor_ids)}``
per fiber type.  Cached values are small (just IDs) and pickle-safe.

Cache invalidation is version-based: a single integer counter
``nrfp:graph_version`` is bumped by signal handlers when relevant
DCIM data changes.  Cache keys embed the current version, so stale
entries simply age out via TTL without explicit deletion.
"""

import logging
import threading
from collections import defaultdict
from django.db.models import Q
from django.core.cache import cache

logger = logging.getLogger(__name__)

# ---- Cache key configuration ----
_VERSION_KEY = "nrfp:graph_version"
_GRAPH_KEY_FMT = "nrfp:devgraph:v{version}:{fiber_type}"
_TTL_SECONDS = 6 * 60 * 60  # 6 hours

# Lock used while building the graph so concurrent requests don't all
# repeat the heavy work after an invalidation.
_build_lock = threading.Lock()

# Process-local cache for {device_id: Device} keyed by (version, fiber_type)
# so full Django ORM model instances are never pickled into Redis/shared cache
# while still staying invalidated across workers via the shared version counter.
_local_devmap_lock = threading.Lock()
_local_devmap_cache = {}


def get_graph_version() -> int:
    """Return the current graph version, initialising it if missing."""
    v = cache.get(_VERSION_KEY)
    if v is None:
        cache.set(_VERSION_KEY, 1, None)  # never expire the version key
        return 1
    return int(v)


def bump_graph_version() -> int:
    """Increment the cache version counter; returns the new version."""
    with _local_devmap_lock:
        _local_devmap_cache.clear()
    try:
        new = cache.incr(_VERSION_KEY)
        logger.info(f"[nrfp cache] graph version bumped to {new}")
        return int(new)
    except ValueError:
        # Key didn't exist – initialise.
        cache.set(_VERSION_KEY, 2, None)
        logger.info("[nrfp cache] graph version initialised to 2")
        return 2


def _graph_key(fiber_type: str) -> str:
    return _GRAPH_KEY_FMT.format(version=get_graph_version(), fiber_type=fiber_type)


def get_device_graph(fiber_type: str):
    """
    Return the cached device adjacency graph for the given fiber type.

    Returns a ``dict[int, set[int]]`` mapping device_id -> neighbor device_ids.
    Builds and caches the graph on a miss.
    """
    key = _graph_key(fiber_type)
    graph = cache.get(key)
    if graph is not None:
        logger.debug(f"[nrfp cache] HIT {key} ({len(graph)} devices)")
        return graph

    # Cache miss – build under a lock to avoid thundering-herd rebuilds.
    with _build_lock:
        # Re-check after acquiring the lock.
        graph = cache.get(key)
        if graph is not None:
            return graph

        logger.info(f"[nrfp cache] MISS {key} – building device graph")
        graph = _build_device_graph(fiber_type)
        cache.set(key, graph, _TTL_SECONDS)
        logger.info(f"[nrfp cache] STORED {key} ({len(graph)} devices, ttl={_TTL_SECONDS}s)")
        return graph


def _build_device_graph(fiber_type: str):
    """
    Build the ODF device adjacency graph for a fiber type.

    Mirrors the graph-construction stage of ``utils.find_fiber_path`` but
    returns only the adjacency dict (keyed by device id).  Heavy lifting:

    1. Collect ODFs with a matching cable (frontport or rearport) or configured
       hybrid FrontPort label.
    2. Add edges for every RearPort cable linking two ODFs (typed or untyped
       hybrid cables).
    3. Add virtual edges for ODFs in the same location.
    4. Add virtual edges for ODFs deemed connectable
       (``utils.are_odfs_connectable`` – same rack / room / tag).

    Source/destination switches are NOT included here; callers add them
    on top when running BFS.
    """
    # Local import to avoid circular dependency at module load.
    from dcim.models import Device, RearPort
    from .utils import fiber_type_q, hybrid_label_q, are_odfs_connectable

    # 1. Collect all ODF devices that participate in this fiber type
    odf_filter = (
        fiber_type_q("frontports__cable__type", fiber_type)
        | fiber_type_q("rearports__cable__type", fiber_type)
        | hybrid_label_q("frontports__label", fiber_type)
    )
    odf_devices_qs = (
        Device.objects.filter(odf_filter, role__slug="odf")
        .select_related("site", "location", "rack", "role")
        .prefetch_related("tags")
        .distinct()
    )
    odfs = {d.id: d for d in odf_devices_qs}

    graph = defaultdict(set)
    if not odfs:
        return {}

    # 2. RearPort cable edges — typed cables AND untyped/blank hybrid cables.
    #    Grouping RearPorts by cable_id finds all ODF pairs sharing a RearPort
    #    cable in a single query without prefetching the non-ORM `link_peers`
    #    property.
    rp_rows = (
        RearPort.objects.filter(device_id__in=odfs.keys(), cable__isnull=False)
        .filter(
            fiber_type_q("cable__type", fiber_type)
            | Q(cable__type__isnull=True)
            | Q(cable__type="")
        )
        .values_list("cable_id", "device_id")
    )
    cable_to_devices = defaultdict(set)
    for cable_id, device_id in rp_rows:
        if cable_id is not None:
            cable_to_devices[cable_id].add(device_id)

    for dev_ids in cable_to_devices.values():
        dev_list = list(dev_ids)
        for i in range(len(dev_list)):
            for j in range(i + 1, len(dev_list)):
                a_id, b_id = dev_list[i], dev_list[j]
                graph[a_id].add(b_id)
                graph[b_id].add(a_id)

    # 3. Same-location virtual edges
    location_devices = defaultdict(set)
    for d in odfs.values():
        if d.location_id:
            location_devices[d.location_id].add(d.id)
    for ids in location_devices.values():
        ids = list(ids)
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                graph[ids[i]].add(ids[j])
                graph[ids[j]].add(ids[i])

    # 4. Tag/room/rack virtual edges via are_odfs_connectable
    devs = list(odfs.values())
    for i in range(len(devs)):
        for j in range(i + 1, len(devs)):
            a, b = devs[i], devs[j]
            if a.id == b.id:
                continue
            if are_odfs_connectable(a, b):
                graph[a.id].add(b.id)
                graph[b.id].add(a.id)

    # Convert defaultdict -> plain dict for clean pickling.
    return {k: set(v) for k, v in graph.items()}


def get_odf_device_map(fiber_type: str):
    """
    Return a cached ``{device_id: Device}`` map for every ODF in the graph.

    Stored process-locally keyed by the shared ``nrfp:graph_version`` counter
    so full ORM model instances are never pickled into Redis/Memcached while
    still staying consistent across workers when cables/devices change.

    Returns a **copy** of the cached dict so callers may mutate it freely
    (e.g. to inject source/destination devices).
    """
    version = get_graph_version()
    local_key = (version, fiber_type)

    with _local_devmap_lock:
        devmap = _local_devmap_cache.get(local_key)
        if devmap is not None:
            logger.debug(f"[nrfp cache] devmap HIT v{version}:{fiber_type} ({len(devmap)} devices)")
            return dict(devmap)

    with _build_lock:
        with _local_devmap_lock:
            devmap = _local_devmap_cache.get(local_key)
            if devmap is not None:
                return dict(devmap)

        from dcim.models import Device

        graph = get_device_graph(fiber_type)
        needed_ids = set(graph.keys())
        for v in graph.values():
            needed_ids.update(v)

        devmap = {
            d.id: d
            for d in Device.objects.filter(id__in=needed_ids)
            .select_related("site", "location", "rack", "role")
            .prefetch_related("tags")
        }

        with _local_devmap_lock:
            # Drop stale versions to bound memory usage
            stale_keys = [k for k in _local_devmap_cache if k[0] != version]
            for sk in stale_keys:
                _local_devmap_cache.pop(sk, None)
            _local_devmap_cache[local_key] = devmap

        logger.info(f"[nrfp cache] devmap STORED v{version}:{fiber_type} ({len(devmap)} devices)")
        return dict(devmap)


# ── Cache warming ──────────────────────────────────────────────────────────

_warmed = False
_warm_lock = threading.Lock()


def warm_cache_async(fiber_types=("smf", "mmf"), delay_seconds: int = 10):
    """
    Schedule a one-shot background thread that pre-builds the device graph
    for the given fiber types.  Safe to call from ``AppConfig.ready()`` –
    the actual work runs after a short delay so DB connections / migrations
    aren't disturbed.
    """
    global _warmed
    with _warm_lock:
        if _warmed:
            return
        _warmed = True

    def _worker():
        import time
        time.sleep(delay_seconds)
        from django.db import close_old_connections
        try:
            for ft in fiber_types:
                logger.info(f"[nrfp cache] warming graph for fiber_type={ft}")
                try:
                    g = get_device_graph(ft)
                    logger.info(f"[nrfp cache] warmed graph fiber_type={ft}: {len(g)} devices")
                except Exception as e:
                    logger.warning(f"[nrfp cache] warm graph failed for {ft}: {e}")
                try:
                    dm = get_odf_device_map(ft)
                    logger.info(f"[nrfp cache] warmed devmap fiber_type={ft}: {len(dm)} devices")
                except Exception as e:
                    logger.warning(f"[nrfp cache] warm devmap failed for {ft}: {e}")
        finally:
            close_old_connections()

    t = threading.Thread(target=_worker, name="nrfp-cache-warmer", daemon=True)
    t.start()
    logger.info(f"[nrfp cache] warmup thread scheduled (delay={delay_seconds}s)")
