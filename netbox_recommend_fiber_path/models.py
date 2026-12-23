"""
NetBox Model Extensions and Custom Field Definitions

This module extends NetBox's existing models (primarily Cable) with custom fields
to support fiber path tracking and management. Rather than creating new models
that would require complex migrations, this approach leverages NetBox's built-in
custom field system for maximum compatibility.

Key Components:
- Custom field definitions for Cable model extension
- Tag-based path grouping system
- Compatibility functions for data retrieval
- Custom field creation utilities

The plugin uses a tag-based approach for grouping cables that belong to the same
fiber path, combined with custom fields for detailed metadata tracking.
"""

import logging
from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _
from django.contrib.contenttypes.models import ContentType

from extras.models import CustomField, Tag
from dcim.models import Cable, Device, Site
from utilities.querysets import RestrictedQuerySet  # Manager with .restrict()

# Try to import ObjectType - location varies by NetBox version
try:
    from core.models import ObjectType
except ImportError:
    try:
        from extras.models import ObjectType
    except ImportError:
        ObjectType = None

# Initialize logger
logger = logging.getLogger(__name__)

# DEPRECATED: Tag prefix for fiber path identification and grouping
# This constant is no longer used as the plugin now uses custom fields instead of tags
# FIBER_PATH_TAG_PREFIX = "fiber-path-"

# Custom field definitions for Cable model extension
# These fields track fiber path metadata without requiring new models
FIBER_PATH_CUSTOM_FIELDS = [
    {
        "name": "fiber_path_request_id",
        "label": "Fiber Path Request ID",
        "type": "text",
        "description": "Unique identifier linking cables that belong to the same fiber path recommendation",
        "filter_logic": "exact",
        "content_types": ["dcim.cable"],
    },
    {
        "name": "fiber_path_segment_order",
        "label": "Segment Order",
        "type": "integer",
        "description": "Sequential order of this cable within its fiber path (0-based indexing)",
        "filter_logic": "exact",
        "content_types": ["dcim.cable"],
    },
    {
        "name": "fiber_path_length",
        "label": "Path Length (segments)",
        "type": "integer",
        "description": "Total number of cable segments in the complete fiber path",
        "filter_logic": "exact",
        "content_types": ["dcim.cable"],
    },
    {
        "name": "fiber_path_strand_count",
        "label": "Fiber Strand Count",
        "type": "integer",
        "description": "Number of fiber strands used per connection (1 for simplex/BiDi, 2 for duplex)",
        "filter_logic": "exact",
        "content_types": ["dcim.cable"],
    },
    {
        "name": "fiber_path_svg_data",
        "label": "Fiber Path SVG Visualization",
        "type": "text",
        "description": "SVG data for the complete fiber path visualization",
        "filter_logic": "exact",
        "content_types": ["dcim.cable"],
    },
    {
        "name": "fiber_path_created_by_user",
        "label": "Created By User",
        "type": "text",
        "description": "Username of the user who created this fiber path",
        "filter_logic": "exact",
        "content_types": ["dcim.cable"],
    },
    {
        "name": "fiber_path_source_device",
        "label": "Source Device",
        "type": "text",
        "description": "Name of the source device for this fiber path",
        "filter_logic": "exact",
        "content_types": ["dcim.cable"],
    },
    {
        "name": "fiber_path_dest_device",
        "label": "Destination Device",
        "type": "text",
        "description": "Name of the destination device for this fiber path",
        "filter_logic": "exact",
        "content_types": ["dcim.cable"],
    },
]

# Custom field for Rack model to track room identification
RACK_CUSTOM_FIELDS = [
    {
        "name": "rack_room_number",
        "label": "Room Number",
        "type": "text",
        "description": "Room identifier for grouping racks in the same physical room. Racks with matching room numbers can use flexible fiber connections.",
        "filter_logic": "exact",
        "content_types": ["dcim.rack"],
    },
]


def create_custom_fields():
    """
    Create custom fields in NetBox for fiber path tracking.

    This function creates the necessary custom fields on the Cable model
    to support fiber path metadata. It should be run manually after
    plugin installation to set up the required database schema.

    The function is idempotent - it will only create fields that don't
    already exist, making it safe to run multiple times.

    Usage:
        python manage.py shell
        >>> from netbox_recommend_fiber_path.models import create_custom_fields
        >>> create_custom_fields()
        >>> exit()
    """
    # Create cable custom fields
    for field in FIBER_PATH_CUSTOM_FIELDS:
        if not CustomField.objects.filter(name=field["name"]).exists():
            cf = CustomField.objects.create(
                name=field["name"],
                label=field.get("label", field["name"]),
                type=field["type"],
                description=field.get("description", ""),
                filter_logic=field.get("filter_logic", "loose"),
                default=field.get("default", None),
                weight=field.get("weight", 100),
                required=field.get("required", False),
            )

            # Add object types - compatible with both NetBox 3.x and 4.x+
            for ct_name in field["content_types"]:
                app, model = ct_name.split(".")
                
                # NetBox 4.x+ uses ObjectType model (in core.models or extras.models)
                if ObjectType is not None:
                    try:
                        # NetBox 4.x: ObjectType uses app_label and model directly
                        object_type = ObjectType.objects.get(app_label=app, model=model)
                        cf.object_types.add(object_type)
                    except Exception as e:
                        logger.warning(f"Could not add ObjectType using app_label/model, trying ContentType fallback: {e}")
                        # Fallback: try using content_type (older NetBox 4.x versions)
                        try:
                            content_type = ContentType.objects.get(app_label=app, model=model)
                            object_type = ObjectType.objects.filter(
                                app_label=content_type.app_label,
                                model=content_type.model
                            ).first()
                            if object_type:
                                cf.object_types.add(object_type)
                            else:
                                logger.error(f"Could not find ObjectType for {app}.{model}")
                        except Exception as e2:
                            logger.error(f"Could not add object type for {app}.{model}: {e2}")
                # NetBox 3.x uses ContentType directly
                elif hasattr(cf, 'content_types'):
                    content_type = ContentType.objects.get(app_label=app, model=model)
                    cf.content_types.add(content_type)
                else:
                    raise Exception(f"Cannot determine how to add content types for NetBox version")
            
            logger.info(f"Created custom field: {field['name']}")
        else:
            logger.debug(f"Custom field already exists: {field['name']}")
    
    # Create rack custom fields
    for field in RACK_CUSTOM_FIELDS:
        if not CustomField.objects.filter(name=field["name"]).exists():
            cf = CustomField.objects.create(
                name=field["name"],
                label=field.get("label", field["name"]),
                type=field["type"],
                description=field.get("description", ""),
                filter_logic=field.get("filter_logic", "loose"),
                default=field.get("default", None),
                weight=field.get("weight", 100),
                required=field.get("required", False),
            )

            # Add object types - compatible with both NetBox 3.x and 4.x+
            for ct_name in field["content_types"]:
                app, model = ct_name.split(".")
                
                # NetBox 4.x+ uses ObjectType model (in core.models or extras.models)
                if ObjectType is not None:
                    try:
                        # NetBox 4.x: ObjectType uses app_label and model directly
                        object_type = ObjectType.objects.get(app_label=app, model=model)
                        cf.object_types.add(object_type)
                    except Exception as e:
                        logger.warning(f"Could not add ObjectType using app_label/model, trying ContentType fallback: {e}")
                        # Fallback: try using content_type (older NetBox 4.x versions)
                        try:
                            content_type = ContentType.objects.get(app_label=app, model=model)
                            object_type = ObjectType.objects.filter(
                                app_label=content_type.app_label,
                                model=content_type.model
                            ).first()
                            if object_type:
                                cf.object_types.add(object_type)
                            else:
                                logger.error(f"Could not find ObjectType for {app}.{model}")
                        except Exception as e2:
                            logger.error(f"Could not add object type for {app}.{model}: {e2}")
                # NetBox 3.x uses ContentType directly
                elif hasattr(cf, 'content_types'):
                    content_type = ContentType.objects.get(app_label=app, model=model)
                    cf.content_types.add(content_type)
                else:
                    raise Exception(f"Cannot determine how to add content types for NetBox version")
            
            logger.info(f"Created custom field: {field['name']}")
        else:
            logger.debug(f"Custom field already exists: {field['name']}")


# Compatibility functions for retrieving fiber path data
def get_cable_termination_devices(cable):
    """
    Extract unique Device objects connected to a Cable across NetBox versions.

    Supports:
    - NetBox 3.3+ / 4.x+: ``cable.a_terminations`` and ``cable.b_terminations``
    - Legacy NetBox <3.3: ``cable.termination_a`` and ``cable.termination_b``
    - Fallback: ``cable.terminations.all()``
    """
    devices = []

    def _add_term(term):
        dev = getattr(term, "device", None) if term is not None else None
        if dev is not None and dev not in devices:
            devices.append(dev)

    # NetBox 3.3+ / 4.x+ multi-termination API
    for attr in ("a_terminations", "b_terminations"):
        terms = getattr(cable, attr, None)
        if terms:
            try:
                for term in terms:
                    _add_term(term)
            except TypeError:
                _add_term(terms)

    # Legacy NetBox <3.3 singular attributes
    if not devices:
        for attr in ("termination_a", "termination_b"):
            _add_term(getattr(cable, attr, None))

    # Fallback to CableTermination queryset if needed
    if not devices and hasattr(cable, "terminations"):
        try:
            for cable_termination in cable.terminations.all():
                term = getattr(cable_termination, "termination", cable_termination)
                _add_term(term)
        except Exception as e:
            logger.debug(f"Could not read terminations for cable {getattr(cable, 'id', '?')}: {e}")

    return devices


def get_recent_fiber_paths(limit=10, user=None):
    """
    Retrieve recently created fiber paths using the custom field tracking system.

    This function provides a way to query fiber paths without requiring a
    dedicated database model. It uses custom fields on cables to identify and group
    cables that belong to fiber paths.

    Args:
        limit (int): Maximum number of fiber paths to return (default: 10)
        user (User): Optional user object to filter paths by preferred sites

    Returns:
        list: List of dictionaries containing fiber path information:
            - request_id (str)
            - source_device (Device|None)
            - destination_device (Device|None)
            - source_device_name (str|None)
            - destination_device_name (str|None)
            - fiber_type (str)
            - created (datetime|None)
            - path_length (int)
            - created_by (str|None)
            - site_name (str)
    """
    from collections import defaultdict
    from datetime import datetime, timedelta, timezone as dt_timezone
    from django.utils import timezone

    # Determine whether to filter by user's preferred sites
    has_site_preferences = False
    preferred_site_ids = set()
    if user and getattr(user, "is_authenticated", False):
        has_site_preferences = UserSitePreference.objects.filter(user=user).exists()
        if has_site_preferences:
            preferred_site_ids = set(
                UserSitePreference.objects.filter(user=user).values_list("site_id", flat=True)
            )
            logger.debug(
                f"Filtering paths for user {getattr(user, 'username', 'unknown')} "
                f"with {len(preferred_site_ids)} preferred sites"
            )

    try:
        cables_qs = Cable.objects.exclude(
            custom_field_data__fiber_path_request_id__isnull=True
        ).exclude(
            custom_field_data__fiber_path_request_id=""
        )
        if user and getattr(user, "is_authenticated", False) and hasattr(cables_qs, "restrict"):
            cables_qs = cables_qs.restrict(user, "view")

        cables_qs = cables_qs.order_by("-created")

        # Group cables by request_id in memory (avoids N+1 queries per request_id)
        grouped = defaultdict(list)
        for cable in cables_qs:
            cfd = getattr(cable, "custom_field_data", None) or {}
            req_id = cfd.get("fiber_path_request_id")
            if req_id:
                grouped[req_id].append(cable)

        logger.debug(f"Found {len(grouped)} unique fiber path request IDs")
    except Exception as e:
        logger.error(f"Error fetching fiber path request IDs: {e}")
        return []

    recent_threshold = timezone.now() - timedelta(hours=1)

    def _safe_segment_order(cable):
        cfd = getattr(cable, "custom_field_data", None) or {}
        val = cfd.get("fiber_path_segment_order")
        try:
            return (0, int(val))
        except (TypeError, ValueError):
            return (1, getattr(cable, "pk", 0) or 0)

    def _safe_created_sort_key(dt):
        if dt is None:
            return (0, datetime.min.replace(tzinfo=dt_timezone.utc))
        if timezone.is_naive(dt):
            dt = timezone.make_aware(dt, dt_timezone.utc)
        return (1, dt)

    # Filter and rank request IDs by earliest cable creation time (newest path first)
    candidate_paths = []
    for request_id, req_cables in grouped.items():
        req_cables.sort(key=_safe_segment_order)

        if has_site_preferences:
            path_in_preferred_sites = False
            is_recent_path = False

            for cable in req_cables:
                created_at = getattr(cable, "created", None)
                if created_at and created_at > recent_threshold:
                    is_recent_path = True

                for dev in get_cable_termination_devices(cable):
                    site_id = getattr(dev, "site_id", None) or getattr(getattr(dev, "site", None), "id", None)
                    if site_id and site_id in preferred_site_ids:
                        path_in_preferred_sites = True
                        break
                if path_in_preferred_sites:
                    break

            if not (path_in_preferred_sites or is_recent_path):
                logger.debug(f"Skipping request ID {request_id} - not in user's preferred sites and not recent")
                continue

        created_times = [getattr(c, "created", None) for c in req_cables if getattr(c, "created", None) is not None]
        path_created = min(created_times) if created_times else None
        candidate_paths.append((request_id, req_cables, path_created))

    candidate_paths.sort(key=lambda item: _safe_created_sort_key(item[2]), reverse=True)
    selected_paths = candidate_paths[:limit]

    # Bulk-load referenced source/destination devices by name in one query
    device_names_to_lookup = set()
    for _, req_cables, _ in selected_paths:
        first_cfd = getattr(req_cables[0], "custom_field_data", None) or {}
        if first_cfd.get("fiber_path_source_device"):
            device_names_to_lookup.add(first_cfd["fiber_path_source_device"])
        if first_cfd.get("fiber_path_dest_device"):
            device_names_to_lookup.add(first_cfd["fiber_path_dest_device"])

    devices_by_name = {}
    if device_names_to_lookup:
        dev_qs = Device.objects.filter(name__in=device_names_to_lookup)
        if user and getattr(user, "is_authenticated", False) and hasattr(dev_qs, "restrict"):
            dev_qs = dev_qs.restrict(user, "view")
        for dev in dev_qs:
            devices_by_name.setdefault(dev.name, dev)

    paths = []
    for request_id, req_cables, path_created in selected_paths:
        try:
            first_cable = req_cables[0]
            last_cable = req_cables[-1]
            fiber_type = getattr(first_cable, "type", None) or "Unknown"

            first_cfd = getattr(first_cable, "custom_field_data", None) or {}
            source_device_name = first_cfd.get("fiber_path_source_device")
            destination_device_name = first_cfd.get("fiber_path_dest_device")

            source_device = devices_by_name.get(source_device_name) if source_device_name else None
            destination_device = devices_by_name.get(destination_device_name) if destination_device_name else None

            if not source_device:
                first_devices = get_cable_termination_devices(first_cable)
                if first_devices:
                    source_device = first_devices[0]

            if not destination_device:
                for dev in get_cable_termination_devices(last_cable):
                    if dev != source_device:
                        destination_device = dev
                        break

            if not source_device_name and source_device:
                source_device_name = source_device.name
            if not destination_device_name and destination_device:
                destination_device_name = destination_device.name

            # Extract site prefix from request ID (format: SITE-PREFIX-XXXXXX)
            site_name = request_id.rsplit("-", 1)[0] if "-" in request_id else "Unknown"

            # Creator metadata (best-effort)
            created_by = first_cfd.get("fiber_path_created_by_user")
            if not created_by:
                for cable in req_cables:
                    cfd = getattr(cable, "custom_field_data", None) or {}
                    created_by = cfd.get("fiber_path_created_by_user")
                    if created_by:
                        break
            if not created_by:
                created_by_user = getattr(first_cable, "created_by", None)
                if created_by_user:
                    created_by = getattr(created_by_user, "username", None)

            paths.append(
                {
                    "request_id": request_id,
                    "source_device": source_device,
                    "destination_device": destination_device,
                    "source_device_name": source_device_name,
                    "destination_device_name": destination_device_name,
                    "fiber_type": fiber_type,
                    "created": path_created or getattr(first_cable, "created", None),
                    "path_length": len(req_cables),
                    "created_by": created_by,
                    "site_name": site_name,
                }
            )
        except Exception as e:
            logger.error(f"Error processing fiber path request ID {request_id}: {e}")

    return paths


class UserSitePreference(models.Model):
    """
    Model to store user-specific site preferences for filtering ODFs.

    This model allows users to select which sites they want to see in the
    fiber path recommendations, providing personalized filtering based on
    the user's operational responsibility or interest.
    """
    # Use manager that provides .restrict() for NetBox permissions integration
    objects = RestrictedQuerySet.as_manager()

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,  # Use swappable user model (NetBox's custom user)
        on_delete=models.CASCADE,
        related_name='site_preferences',
        verbose_name=_('User')
    )
    site = models.ForeignKey(
        Site,
        on_delete=models.CASCADE,
        related_name='user_preferences',
        verbose_name=_('Site')
    )
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('user', 'site')
        verbose_name = _('User Site Preference')
        verbose_name_plural = _('User Site Preferences')

    def __str__(self):
        u = getattr(self.user, "username", str(self.user))
        s = getattr(self.site, "name", str(self.site))
        return f"{u} - {s}"


def get_user_preferred_sites(user):
    """
    Get the list of sites that a user has configured as preferred.

    Args:
        user: Django User instance

    Returns:
        QuerySet: Site objects that the user has marked as preferred.
                 If no preferences are set, returns all sites.
    """
    if not user or not getattr(user, "is_authenticated", False):
        return Site.objects.all()

    user_sites = UserSitePreference.objects.filter(user=user).values_list('site', flat=True)

    if user_sites.exists():
        return Site.objects.filter(id__in=user_sites)
    else:
        # If user has no preferences set, show all sites
        return Site.objects.all()


def get_filtered_odf_devices_for_user(user, fiber_type=None):
    """
    Get ODF devices filtered by user's site preferences and fiber type.

    Args:
        user: Django User instance
        fiber_type: Optional fiber type filter ('smf' or 'mmf').
                    Matches sub-types as well (e.g. smf-os2, mmf-om3).

    Returns:
        QuerySet: Device objects filtered by user preferences
    """
    from dcim.models import Device
    from django.db.models import Q
    from .utils import fiber_type_q, hybrid_label_q

    # Get user's preferred sites
    preferred_sites = get_user_preferred_sites(user)

    # Build base query for ODF devices
    query = Q(role__slug="odf", site__in=preferred_sites)

    # Add fiber type filter if specified (supports sub-types like smf-os2, mmf-om3, and hybrid labels)
    if fiber_type:
        query &= (
            fiber_type_q("frontports__cable__type", fiber_type)
            | fiber_type_q("rearports__cable__type", fiber_type)
            | hybrid_label_q("frontports__label", fiber_type)
        )

    return Device.objects.filter(query).distinct().order_by('site__name', 'name')
