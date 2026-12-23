from netbox.plugins import PluginMenu, PluginMenuButton, PluginMenuItem

recommend_item = PluginMenuItem(
    link='plugins:netbox_recommend_fiber_path:home',
    link_text='Fiber Path Recommender',
    buttons=(
        PluginMenuButton(
            link='plugins:netbox_recommend_fiber_path:recommend_fiber_path',
            title='Calculate New Path',
            icon_class='mdi mdi-map-marker-path',
        ),
        PluginMenuButton(
            link='plugins:netbox_recommend_fiber_path:settings',
            title='User Settings',
            icon_class='mdi mdi-cog',
        ),
        PluginMenuButton(
            link='plugins:netbox_recommend_fiber_path:documentation',
            title='Documentation',
            icon_class='mdi mdi-book-open-page-variant',
        ),
    ),
)

menu = PluginMenu(
    label='Fiber Paths',
    icon_class='mdi mdi-map-marker-path',
    groups=(
        ('Fiber Path Recommender', (recommend_item,)),
    ),
)

# Keep this disabled so NetBox renders the plugin as a top-level menu via
# `menu` instead of under the shared Plugins menu.
menu_items = ()
