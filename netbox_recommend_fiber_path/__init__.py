"""
NetBox Recommend Fiber Path Plugin Configuration

This module defines the plugin configuration for the NetBox Recommended Fiber Path plugin.
The plugin provides intelligent fiber path recommendations using breadth-first search algorithms
to find optimal routes through fiber infrastructure.

Author: PavoHome
Version: 4.5.0
License: MIT
"""

from netbox.plugins import PluginConfig

DEFAULT_HYBRID_PORT_LABELS = {
    "smf": ["Singlemode", "Singelmode"],
    "mmf": ["Multimode"],
}


class NetBoxRecommendFiberPathConfig(PluginConfig):
    """
    Configuration class for the NetBox Recommended Fiber Path plugin.

    This plugin extends NetBox to provide automated fiber path discovery and visualization
    capabilities for data center and network infrastructure management.

    Key Features:
    - Breadth-first search pathfinding algorithms
    - Support for SMF and MMF fiber types
    - SVG visualization generation
    - Automated cable record creation
    - Tag-based path organization
    - Dual path support for redundancy

    Plugin Integration:
    - Extends NetBox Cable model with custom fields
    - Adds navigation menu items
    - Provides dedicated views and templates
    - Integrates with NetBox permissions system
    """

    name = 'netbox_recommend_fiber_path'
    verbose_name = 'Recommend Fiber Path'
    description = 'A plugin to recommend fiber paths in NetBox using intelligent algorithms.'
    version = '4.5.0'
    author = 'PavoHome'
    author_email = ''
    base_url = 'recommend-fiber-path'
    required_settings = []
    default_settings = {
        'hybrid_port_labels': {
            'smf': list(DEFAULT_HYBRID_PORT_LABELS['smf']),
            'mmf': list(DEFAULT_HYBRID_PORT_LABELS['mmf']),
        },
    }
    default_auto_field = 'django.db.models.BigAutoField'
    package = 'netbox_recommend_fiber_path'

    def ready(self):
        """
        Called when the plugin is ready to be used.

        This method is invoked by NetBox during the plugin loading process.
        It imports the URL configuration and performs any necessary initialization.

        Note: Custom field creation is handled separately to avoid initialization
        issues. Use the create_custom_fields() function manually after plugin
        installation.

        Manual Custom Field Creation:
        ```python
        python manage.py shell
        >>> from netbox_recommend_fiber_path.models import create_custom_fields
        >>> create_custom_fields()
        ```
        """
        super().ready()
        from . import urls

        # Custom fields are created manually to avoid Django initialization issues
        # This ensures the plugin loads correctly even if custom fields don't exist yet

        # ── Device-graph caching: connect invalidation signals and warm cache ──
        # Skip during management commands like migrate/collectstatic where
        # the DB schema may not be ready or the work is wasteful.
        import sys
        skip_cmds = {"migrate", "makemigrations", "collectstatic", "test",
                     "shell", "dbshell", "createsuperuser", "loaddata", "dumpdata"}
        running_skip_cmd = any(arg in skip_cmds for arg in sys.argv[1:2])

        try:
            from . import signals as _nrfp_signals
            _nrfp_signals.connect_signals()
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(
                f"[nrfp] could not connect cache signals: {e}"
            )

        if not running_skip_cmd:
            try:
                from .cache import warm_cache_async
                warm_cache_async(fiber_types=("smf", "mmf"), delay_seconds=10)
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning(
                    f"[nrfp] could not schedule cache warm-up: {e}"
                )


# Export the configuration for NetBox to use
config = NetBoxRecommendFiberPathConfig
