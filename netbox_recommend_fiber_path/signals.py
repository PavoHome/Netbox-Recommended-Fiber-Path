"""
Signal handlers that invalidate the device-graph cache when relevant
DCIM data changes.

Strategy: rather than enumerate cache keys, we bump a single version
counter (``nrfp:graph_version``).  All cache keys embed this version,
so old entries are simply ignored and age out via TTL.

Triggers
========
* ``Cable`` / ``CableTermination`` create / update / delete – any cable change
  can affect inter-ODF connectivity.
* ``Device`` save / delete (when role.slug == 'odf' OR when an ODF's role is
  changed away from 'odf').
* ``Device.tags`` M2M changes on ODF devices (tag-based connectivity).
* ``Rack`` save / delete (``rack_room_number`` custom field changes).
* ``FrontPort`` / ``RearPort`` / ``PortMapping`` save / delete (hybrid labels,
  port mappings, cable attachments).
"""

import logging

from django.db.models.signals import m2m_changed, post_delete, post_save, pre_save
from django.dispatch import receiver

from .cache import bump_graph_version

logger = logging.getLogger(__name__)


def _invalidate(reason: str):
    try:
        bump_graph_version()
        logger.debug(f"[nrfp signals] invalidated: {reason}")
    except Exception as e:
        logger.warning(f"[nrfp signals] invalidation error ({reason}): {e}")


def _device_role_slug(device) -> str:
    try:
        return getattr(getattr(device, "role", None), "slug", "") or ""
    except Exception:
        return ""


def connect_signals():
    """Wire up the receivers.  Called from ``AppConfig.ready``."""
    from dcim.models import Cable, CableTermination, Device, FrontPort, Rack, RearPort

    @receiver(post_save, sender=Cable, dispatch_uid="nrfp_cable_save")
    def _cable_saved(sender, instance, **kwargs):
        _invalidate(f"Cable {instance.pk} saved")

    @receiver(post_delete, sender=Cable, dispatch_uid="nrfp_cable_delete")
    def _cable_deleted(sender, instance, **kwargs):
        _invalidate(f"Cable {instance.pk} deleted")

    @receiver(post_save, sender=CableTermination, dispatch_uid="nrfp_cable_term_save")
    def _cable_term_saved(sender, instance, **kwargs):
        _invalidate(f"CableTermination {instance.pk} saved")

    @receiver(post_delete, sender=CableTermination, dispatch_uid="nrfp_cable_term_delete")
    def _cable_term_deleted(sender, instance, **kwargs):
        _invalidate(f"CableTermination {instance.pk} deleted")

    @receiver(pre_save, sender=Device, dispatch_uid="nrfp_device_pre_save")
    def _device_pre_save(sender, instance, **kwargs):
        # Detect devices whose role is being changed away from 'odf'
        instance._nrfp_was_odf = False
        if instance.pk and _device_role_slug(instance) != "odf":
            try:
                old_slug = (
                    Device.objects.filter(pk=instance.pk)
                    .values_list("role__slug", flat=True)
                    .first()
                )
                instance._nrfp_was_odf = old_slug == "odf"
            except Exception:
                pass

    @receiver(post_save, sender=Device, dispatch_uid="nrfp_device_save")
    def _device_saved(sender, instance, **kwargs):
        if _device_role_slug(instance) == "odf" or getattr(instance, "_nrfp_was_odf", False):
            _invalidate(f"ODF Device {instance.pk} saved")

    @receiver(post_delete, sender=Device, dispatch_uid="nrfp_device_delete")
    def _device_deleted(sender, instance, **kwargs):
        if _device_role_slug(instance) == "odf":
            _invalidate(f"ODF Device {instance.pk} deleted")

    # Tag M2M changes on ODF devices affect tag-based connectivity
    try:
        device_tags_through = Device.tags.through

        @receiver(m2m_changed, sender=device_tags_through, dispatch_uid="nrfp_device_tags_changed")
        def _device_tags_changed(sender, instance, action, **kwargs):
            if action in ("post_add", "post_remove", "post_clear"):
                if isinstance(instance, Device):
                    if _device_role_slug(instance) == "odf":
                        _invalidate(f"ODF Device {instance.pk} tags {action}")
                else:
                    # Reverse M2M change from Tag side
                    _invalidate(f"Tag {getattr(instance, 'pk', '?')} devices {action}")
    except Exception as e:
        logger.debug(f"[nrfp signals] could not connect Device.tags m2m signal: {e}")

    @receiver(post_save, sender=Rack, dispatch_uid="nrfp_rack_save")
    def _rack_saved(sender, instance, **kwargs):
        _invalidate(f"Rack {instance.pk} saved")

    @receiver(post_delete, sender=Rack, dispatch_uid="nrfp_rack_delete")
    def _rack_deleted(sender, instance, **kwargs):
        _invalidate(f"Rack {instance.pk} deleted")

    @receiver(post_save, sender=FrontPort, dispatch_uid="nrfp_frontport_save")
    def _frontport_saved(sender, instance, **kwargs):
        if _device_role_slug(getattr(instance, "device", None)) == "odf":
            _invalidate(f"ODF FrontPort {instance.pk} saved")

    @receiver(post_delete, sender=FrontPort, dispatch_uid="nrfp_frontport_delete")
    def _frontport_deleted(sender, instance, **kwargs):
        if _device_role_slug(getattr(instance, "device", None)) == "odf":
            _invalidate(f"ODF FrontPort {instance.pk} deleted")

    @receiver(post_save, sender=RearPort, dispatch_uid="nrfp_rearport_save")
    def _rearport_saved(sender, instance, **kwargs):
        if _device_role_slug(getattr(instance, "device", None)) == "odf":
            _invalidate(f"ODF RearPort {instance.pk} saved")

    @receiver(post_delete, sender=RearPort, dispatch_uid="nrfp_rearport_delete")
    def _rearport_deleted(sender, instance, **kwargs):
        if _device_role_slug(getattr(instance, "device", None)) == "odf":
            _invalidate(f"ODF RearPort {instance.pk} deleted")

    # NetBox 4.5+ PortMapping changes
    try:
        from dcim.models import PortMapping

        @receiver(post_save, sender=PortMapping, dispatch_uid="nrfp_portmapping_save")
        def _portmapping_saved(sender, instance, **kwargs):
            _invalidate(f"PortMapping {instance.pk} saved")

        @receiver(post_delete, sender=PortMapping, dispatch_uid="nrfp_portmapping_delete")
        def _portmapping_deleted(sender, instance, **kwargs):
            _invalidate(f"PortMapping {instance.pk} deleted")
    except ImportError:
        pass

    logger.info("[nrfp signals] cache-invalidation signals connected")
