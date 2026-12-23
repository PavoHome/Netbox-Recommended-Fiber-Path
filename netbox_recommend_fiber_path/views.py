# Python

from collections import defaultdict
import json
import logging
from urllib.parse import quote

from django import forms
from django.contrib import messages
from django.contrib.auth.mixins import PermissionRequiredMixin
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from dcim.models import Cable, Device, FrontPort, Interface, RearPort, Site

from .models import (
    UserSitePreference,
    get_cable_termination_devices,
    get_recent_fiber_paths,
    get_user_preferred_sites,
)
from .utils import (
    ALL_FIBER_TYPES,
    build_path_display,
    find_fiber_path_for_switches,
    find_two_fiber_paths_for_switches,
    generate_fiber_path_svg,
    get_hybrid_label_map,
    hybrid_label_q,
    matches_fiber_type,
    sanitize_svg,
    save_fiber_path,
    save_full_fiber_path_with_connectors,
)

logger = logging.getLogger(__name__)


def _restrict_qs(qs, user, action="view"):
    """Apply NetBox object-level permissions when available."""
    if user and getattr(user, "is_authenticated", False) and hasattr(qs, "restrict"):
        return qs.restrict(user, action)
    return qs


class HomeView(PermissionRequiredMixin, View):
    permission_required = ["dcim.view_device"]
    template_name = "netbox_recommend_fiber_path/home.html"

    def get(self, request):
        logger.debug("HomeView.get() called")

        recent_paths = get_recent_fiber_paths(limit=10, user=request.user)
        has_site_preferences = (
            UserSitePreference.objects.filter(user=request.user).exists()
            if getattr(request.user, "is_authenticated", False)
            else False
        )
        logger.debug(
            f"Found {len(recent_paths)} recent paths for user "
            f"{request.user.username if request.user.is_authenticated else 'anonymous'}"
        )

        context = {
            "recent_paths": recent_paths,
            "has_site_preferences": has_site_preferences,
        }
        return render(request, self.template_name, context)


def _build_device_fiber_type_map():
    """
    Build {device_id: "smf,mmf"} for every device that has at least one fiber
    cable on a FrontPort or RearPort, or configured hybrid FrontPort labels.
    """
    device_types = defaultdict(set)

    fp_rows = (
        FrontPort.objects
        .filter(cable__type__in=ALL_FIBER_TYPES)
        .values_list("device_id", "cable__type")
    )
    rp_rows = (
        RearPort.objects
        .filter(cable__type__in=ALL_FIBER_TYPES)
        .values_list("device_id", "cable__type")
    )
    for dev_id, ctype in list(fp_rows) + list(rp_rows):
        if not ctype:
            continue
        if ctype.startswith("smf"):
            device_types[dev_id].add("smf")
        elif ctype.startswith("mmf"):
            device_types[dev_id].add("mmf")

    # Hybrid ODFs: FrontPort label indicates fiber type (configurable via PLUGINS_CONFIG)
    hybrid_map = get_hybrid_label_map()
    if hybrid_map:
        hybrid_fp_rows = (
            FrontPort.objects
            .filter(hybrid_label_q("label"))
            .values_list("device_id", "label")
        )
        for dev_id, label in hybrid_fp_rows:
            base_type = hybrid_map.get((label or "").strip().lower())
            if base_type:
                device_types[dev_id].add(base_type)

    return {dev_id: ",".join(sorted(types)) for dev_id, types in device_types.items()}


class DeviceSelect(forms.Select):
    """Custom Select widget to add data-fiber-type attributes to options.

    The form is responsible for setting ``self.fiber_type_map`` (a dict of
    {device_id: "smf"|"mmf"|"smf,mmf"}) before rendering. This avoids the
    O(N) per-option SQL queries that this widget used to perform.
    """

    fiber_type_map = None  # populated by the form __init__

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        if value and value.value and self.fiber_type_map is not None:
            try:
                device_id = int(value.value)
                option["attrs"]["data-fiber-type"] = self.fiber_type_map.get(device_id, "")
            except (ValueError, TypeError):
                option["attrs"]["data-fiber-type"] = ""
        return option


class RecommendFiberPathForm(forms.Form):
    source_device = forms.ModelChoiceField(
        queryset=Device.objects.none(),
        label="Source Device (Switch or ODF)",
        widget=DeviceSelect,
    )
    destination_device = forms.ModelChoiceField(
        queryset=Device.objects.none(),
        label="Destination Device (Switch or ODF)",
        widget=DeviceSelect,
    )
    max_jumps = forms.IntegerField(required=True, min_value=1, max_value=20, initial=5, label="Max Number of Jumps")
    FIBER_TYPE_CHOICES = [
        ("mmf", "Multimode (MM)"),
        ("smf", "Singlemode (SM)"),
    ]
    fiber_type = forms.ChoiceField(
        choices=FIBER_TYPE_CHOICES,
        required=True,
        initial="smf",
        label="Fiber Type",
    )

    STRAND_COUNT_CHOICES = [
        (1, "Simplex (1 strand) - BiDi SFPs"),
        (2, "Duplex (2 strands) - Standard"),
    ]
    strand_count = forms.ChoiceField(
        choices=STRAND_COUNT_CHOICES,
        required=True,
        initial=2,
        label="Fiber Strand Count",
        help_text="Choose 1 for bidirectional SFPs (single fiber) or 2 for standard duplex connections",
    )

    two_paths = forms.BooleanField(required=False, initial=False, label="Find Two Distinct Paths")

    def __init__(self, *args, **kwargs):
        user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)

        base_qs = _restrict_qs(Device.objects.all(), user, "view")
        if user and getattr(user, "is_authenticated", False):
            preferred_sites = get_user_preferred_sites(user)
            base_qs = base_qs.filter(site__in=preferred_sites)

        ordered_qs = base_qs.distinct().order_by("site__name", "name")
        self.fields["source_device"].queryset = ordered_qs
        self.fields["destination_device"].queryset = ordered_qs

        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(f"RecommendFiberPathForm initialized with {ordered_qs.count()} devices.")

        try:
            fiber_type_map = _build_device_fiber_type_map()
            self.fields["source_device"].widget.fiber_type_map = fiber_type_map
            self.fields["destination_device"].widget.fiber_type_map = fiber_type_map
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Could not build device fiber-type map: {e}")

    def clean(self):
        cleaned_data = super().clean()
        source = cleaned_data.get("source_device")
        dest = cleaned_data.get("destination_device")
        if source and dest and source.pk == dest.pk:
            raise forms.ValidationError("Source device and destination device must be different.")
        return cleaned_data


class RecommendFiberPathView(PermissionRequiredMixin, View):
    permission_required = ["dcim.view_device", "dcim.view_cable"]
    template_name = "netbox_recommend_fiber_path/recommend.html"

    def get(self, request):
        form = RecommendFiberPathForm(user=request.user)
        context = {
            "form": form,
            "path": None,
            "path2": None,
            "path_display": None,
            "path_display2": None,
            "strand_count": 2,
            "fiber_type": "smf",
            "svg_data": None,
            "svg_data2": None,
            "same_location_source_devices": None,
            "same_location_destination_devices": None,
            "no_path_diagnostic": None,
            "source_is_switch": False,
            "destination_is_switch": False,
            "source_odf": None,
            "destination_odf": None,
            "source_odf2": None,
            "destination_odf2": None,
            "source_odfs_tried": None,
            "destination_odfs_tried": None,
            "source_device": None,
            "destination_device": None,
        }
        return render(request, self.template_name, context)

    def post(self, request):
        form = RecommendFiberPathForm(request.POST, user=request.user)
        path = None
        path2 = None
        svg_data = None
        svg_data2 = None
        same_location_source_devices = None
        same_location_destination_devices = None
        no_path_diagnostic = None
        source_odf = None
        destination_odf = None
        source_odf2 = None
        destination_odf2 = None
        source_odfs_tried = []
        destination_odfs_tried = []
        source_is_switch = False
        destination_is_switch = False
        source_device = None
        destination_device = None
        strand_count = 2
        fiber_type = "smf"

        if form.is_valid():
            source_device = form.cleaned_data["source_device"]
            destination_device = form.cleaned_data["destination_device"]
            max_jumps = form.cleaned_data["max_jumps"]
            fiber_type = form.cleaned_data["fiber_type"]
            strand_count = int(form.cleaned_data["strand_count"])
            two_paths = form.cleaned_data["two_paths"]

            logger.debug(f"Selected fiber_type in form: {fiber_type}")
            logger.debug(f"Selected strand_count in form: {strand_count}")

            source_is_switch = not (source_device.role and source_device.role.slug == "odf")
            destination_is_switch = not (destination_device.role and destination_device.role.slug == "odf")

            request.session["selected_fiber_type"] = fiber_type
            request.session["selected_strand_count"] = strand_count

            same_location_source_devices = []
            same_location_destination_devices = []

            if source_device.location:
                same_location_source_devices = list(
                    _restrict_qs(
                        Device.objects.filter(location=source_device.location).exclude(role__slug="odf"),
                        request.user,
                        "view",
                    ).order_by("name")
                )

            if destination_device.location:
                same_location_destination_devices = list(
                    _restrict_qs(
                        Device.objects.filter(location=destination_device.location).exclude(role__slug="odf"),
                        request.user,
                        "view",
                    ).order_by("name")
                )

            # Build base URL for SVG hyperlinks (e.g. 'https://netbox.example.com')
            base_url = request.build_absolute_uri("/").rstrip("/")

            try:
                if two_paths:
                    logger.debug(f"Finding two fiber paths with fiber_type={fiber_type}, strand_count={strand_count}")
                    sw_result = find_two_fiber_paths_for_switches(
                        source_device, destination_device, max_jumps, fiber_type, strand_count=strand_count
                    )
                    source_odf = sw_result.get("source_odf1")
                    destination_odf = sw_result.get("destination_odf1")
                    source_odf2 = sw_result.get("source_odf2")
                    destination_odf2 = sw_result.get("destination_odf2")
                    source_odfs_tried = sw_result.get("source_odfs_tried", [])
                    destination_odfs_tried = sw_result.get("destination_odfs_tried", [])

                    result1 = sw_result.get("result1")
                    result2 = sw_result.get("result2")

                    # Process path 1
                    if result1 and isinstance(result1, dict):
                        no_path_diagnostic = result1.get("no_path_diagnostic")
                    elif result1 and isinstance(result1, tuple):
                        front_port_path, _, _ = result1
                        if self._validate_path_fiber_type(front_port_path, fiber_type):
                            path = front_port_path
                            try:
                                svg_data = generate_fiber_path_svg(front_port_path, strand_count, base_url=base_url)
                                logger.debug(f"Path 1 validated with fiber_type={fiber_type}")
                            except Exception as svg_error:
                                logger.warning(f"Could not generate SVG for path 1: {svg_error}")
                                svg_data = None
                        else:
                            logger.warning(f"Path 1 didn't match required fiber type: {fiber_type}")

                    # Process path 2
                    if result2 and isinstance(result2, tuple):
                        front_port_path2, _, _ = result2
                        if self._validate_path_fiber_type(front_port_path2, fiber_type):
                            path2 = front_port_path2
                            try:
                                svg_data2 = generate_fiber_path_svg(front_port_path2, strand_count, base_url=base_url)
                                logger.debug(f"Path 2 validated with fiber_type={fiber_type}")
                            except Exception as svg_error:
                                logger.warning(f"Could not generate SVG for path 2: {svg_error}")
                                svg_data2 = None
                        else:
                            logger.warning(f"Path 2 didn't match required fiber type: {fiber_type}")
                            source_odf2 = None
                            destination_odf2 = None
                else:
                    logger.debug(f"Finding single fiber path with fiber_type={fiber_type}, strand_count={strand_count}")
                    sw_result = find_fiber_path_for_switches(
                        source_device, destination_device, max_jumps, fiber_type, strand_count=strand_count
                    )
                    source_odf = sw_result.get("source_odf")
                    destination_odf = sw_result.get("destination_odf")
                    source_odfs_tried = sw_result.get("source_odfs_tried", [])
                    destination_odfs_tried = sw_result.get("destination_odfs_tried", [])

                    result = sw_result.get("result")
                    if result and isinstance(result, dict):
                        no_path_diagnostic = result.get("no_path_diagnostic")
                    elif result and isinstance(result, tuple):
                        front_port_path, _, _ = result
                        if self._validate_path_fiber_type(front_port_path, fiber_type):
                            path = front_port_path
                            try:
                                svg_data = generate_fiber_path_svg(front_port_path, strand_count, base_url=base_url)
                                logger.debug(f"Path validated with fiber_type={fiber_type}")
                            except Exception as svg_error:
                                logger.warning(f"Could not generate SVG for path: {svg_error}")
                                svg_data = None
                        else:
                            logger.warning(f"Path didn't match required fiber type: {fiber_type}")
            except Exception as path_error:
                logger.error(f"Error during path finding: {path_error}", exc_info=True)

        context = {
            "form": form,
            "path": path,
            "path2": path2,
            "path_display": build_path_display(path, strand_count) if path else None,
            "path_display2": build_path_display(path2, strand_count) if path2 else None,
            "strand_count": strand_count,
            "fiber_type": fiber_type,
            "svg_data": svg_data,
            "svg_data2": svg_data2,
            "same_location_source_devices": same_location_source_devices,
            "same_location_destination_devices": same_location_destination_devices,
            "no_path_diagnostic": no_path_diagnostic,
            "source_is_switch": source_is_switch,
            "destination_is_switch": destination_is_switch,
            "source_odf": source_odf,
            "destination_odf": destination_odf,
            "source_odf2": source_odf2,
            "destination_odf2": destination_odf2,
            "source_odfs_tried": source_odfs_tried,
            "destination_odfs_tried": destination_odfs_tried,
            "source_device": source_device,
            "destination_device": destination_device,
        }
        return render(request, self.template_name, context)

    def _validate_path_fiber_type(self, front_port_path, required_fiber_type):
        """
        Validate that all connections in the path use the specified fiber type.
        Returns True if all cables match the required fiber type, False otherwise.
        """
        if not front_port_path or len(front_port_path) < 2:
            return True

        hybrid_map = get_hybrid_label_map()
        logger.debug(f"Validating path with {len(front_port_path)} ports for fiber_type={required_fiber_type}")

        for i in range(len(front_port_path) - 1):
            current_port = front_port_path[i]
            next_port = front_port_path[i + 1]

            if not hasattr(current_port, "cable") or current_port.cable is None:
                continue

            cable = current_port.cable
            if not matches_fiber_type(cable.type, required_fiber_type):
                # Fallback: hybrid cables have empty/null type; check configured FrontPort label
                if not cable.type:
                    fp_label = (current_port.label or "").strip().lower()
                    label_type = hybrid_map.get(fp_label)
                    if label_type is not None:
                        if label_type != required_fiber_type:
                            logger.warning(
                                f"Hybrid port {current_port} label '{fp_label}' mismatches required {required_fiber_type}"
                            )
                            return False
                        continue
                logger.warning(
                    f"Cable between {current_port} and {next_port} has mismatched type: {cable.type} != {required_fiber_type}"
                )
                return False

        logger.debug(f"Path validation successful for fiber_type={required_fiber_type}")
        return True


class SaveFiberPathView(PermissionRequiredMixin, View):
    permission_required = ["dcim.add_cable"]

    def post(self, request):
        session_fiber_type = request.session.get("selected_fiber_type")
        session_strand_count = request.session.get("selected_strand_count", 2)

        try:
            if request.content_type == "application/json":
                data = json.loads(request.body or "{}")
                if not isinstance(data, dict):
                    return JsonResponse({"success": False, "error": "Invalid JSON payload."}, status=400)
                path_ids = data.get("path", [])
                fiber_type = data.get("fiber_type") or session_fiber_type or "smf"
                raw_strand_count = data.get("strand_count")
                if raw_strand_count in (None, ""):
                    raw_strand_count = session_strand_count or 2
                strand_count = int(raw_strand_count)
                connected_source_port_id = data.get("connected_source_port", "")
                connected_destination_port_id = data.get("connected_destination_port", "")
            else:
                path_ids = request.POST.getlist("path[]")
                fiber_type = request.POST.get("fiber_type") or session_fiber_type or "smf"
                raw_strand_count = request.POST.get("strand_count") or session_strand_count or 2
                strand_count = int(raw_strand_count)
                connected_source_port_id = request.POST.get("connected_source_port", "")
                connected_destination_port_id = request.POST.get("connected_destination_port", "")
        except (json.JSONDecodeError, ValueError, TypeError) as e:
            return JsonResponse({"success": False, "error": f"Invalid request payload: {e}"}, status=400)

        if not isinstance(path_ids, list) or not path_ids:
            return JsonResponse({"success": False, "error": "No path provided."}, status=400)

        if strand_count not in (1, 2):
            return JsonResponse({"success": False, "error": "Invalid strand_count. Must be 1 or 2."}, status=400)

        if fiber_type not in ("smf", "mmf") and fiber_type not in ALL_FIBER_TYPES:
            return JsonResponse({"success": False, "error": f"Invalid fiber_type: {fiber_type}."}, status=400)

        logger.debug(
            f"SaveFiberPathView: path_ids={path_ids}, fiber_type={fiber_type}, "
            f"strand_count={strand_count}, source_port={connected_source_port_id}, dest_port={connected_destination_port_id}"
        )

        base_url = request.build_absolute_uri("/").rstrip("/")

        if connected_source_port_id or connected_destination_port_id:

            def get_port(port_id, prefer_interface=False):
                if not port_id:
                    return None
                models_order = (Interface, FrontPort) if prefer_interface else (FrontPort, Interface)
                for model in models_order:
                    try:
                        return model.objects.get(pk=port_id)
                    except (model.DoesNotExist, ValueError, TypeError):
                        continue
                logger.error(f"Port not found with ID {port_id}")
                return None

            first_port = get_port(path_ids[0])
            last_port = get_port(path_ids[-1])

            if not first_port or not last_port:
                return JsonResponse({"success": False, "error": "Invalid path endpoints."}, status=400)

            source_port = get_port(connected_source_port_id, prefer_interface=True)
            dest_port = get_port(connected_destination_port_id, prefer_interface=True)

            result = save_full_fiber_path_with_connectors(
                source_device_port_id=connected_source_port_id if source_port else None,
                source_connecting_port_id=first_port.id,
                fiber_path_ids=path_ids,
                destination_connecting_port_id=last_port.id,
                destination_device_port_id=connected_destination_port_id if dest_port else None,
                fiber_type=fiber_type,
                strand_count=strand_count,
                user=request.user,
                base_url=base_url,
            )
        else:
            result = save_fiber_path(
                path_ids, fiber_type, strand_count=strand_count, user=request.user, base_url=base_url
            )

        if result.get("success"):
            request_id = None
            if "message" in result and "request ID: " in result["message"]:
                try:
                    request_id = result["message"].split("request ID: ")[1].strip()
                except IndexError:
                    pass

            if request_id:
                redirect_url = reverse(
                    "plugins:netbox_recommend_fiber_path:view_saved_svg",
                    kwargs={"request_id": request_id},
                )
            else:
                redirect_url = reverse("plugins:netbox_recommend_fiber_path:home")
                if "message" in result:
                    redirect_url += f"?message={quote(result['message'])}"

            return JsonResponse(
                {
                    "success": True,
                    "message": result.get("message", "Path saved successfully."),
                    "request_id": request_id,
                    "redirect": redirect_url,
                }
            )
        else:
            if result.get("partial_success"):
                redirect_url = reverse("plugins:netbox_recommend_fiber_path:home")
                partial_message = "Path partially created with some issues: " + result.get("error", "")
                redirect_url += f"?message={quote(partial_message)}"

                return JsonResponse(
                    {
                        "success": True,
                        "message": partial_message,
                        "request_id": result.get("request_id"),
                        "redirect": redirect_url,
                    }
                )
            return JsonResponse({"success": False, "error": result.get("error", "Failed to save path.")}, status=400)


class CalculatePathView(PermissionRequiredMixin, View):
    """JSON endpoint to calculate a recommended fiber path programmatically."""

    permission_required = ["dcim.view_device", "dcim.view_cable"]

    def post(self, request):
        try:
            data = json.loads(request.body or "{}") if request.content_type == "application/json" else request.POST
            source_id = data.get("source_device")
            dest_id = data.get("destination_device")
            max_jumps = int(data.get("max_jumps", 5))
            fiber_type = data.get("fiber_type", "smf")
            strand_count = int(data.get("strand_count", 2))
        except (json.JSONDecodeError, ValueError, TypeError) as e:
            return JsonResponse({"success": False, "error": f"Invalid parameters: {e}"}, status=400)

        if not source_id or not dest_id:
            return JsonResponse(
                {"success": False, "error": "source_device and destination_device are required."}, status=400
            )
        if max_jumps < 1 or max_jumps > 20 or strand_count not in (1, 2) or fiber_type not in ("smf", "mmf"):
            return JsonResponse({"success": False, "error": "Invalid max_jumps, strand_count, or fiber_type."}, status=400)

        device_qs = _restrict_qs(Device.objects.all(), request.user, "view")
        try:
            source_device = device_qs.get(pk=source_id)
            dest_device = device_qs.get(pk=dest_id)
        except (Device.DoesNotExist, ValueError, TypeError):
            return JsonResponse({"success": False, "error": "Source or destination device not found."}, status=404)

        sw_result = find_fiber_path_for_switches(
            source_device, dest_device, max_jumps, fiber_type, strand_count=strand_count
        )
        result = sw_result.get("result")
        if result and isinstance(result, tuple):
            front_port_path, _, _ = result
            return JsonResponse(
                {
                    "success": True,
                    "path": [
                        {
                            "port_id": p.id,
                            "port_name": p.name,
                            "device_id": p.device.id,
                            "device_name": p.device.name,
                        }
                        for p in front_port_path
                    ],
                }
            )
        if result and isinstance(result, dict):
            return JsonResponse({"success": False, "diagnostic": result.get("no_path_diagnostic")}, status=404)
        return JsonResponse({"success": False, "error": "No fiber path found."}, status=404)


class GetFiberTypeView(PermissionRequiredMixin, View):
    permission_required = ["dcim.view_device"]

    def get(self, request):
        device_id = request.GET.get("device_id")
        logger.debug(f"GetFiberTypeView called with device_id={device_id}")
        try:
            device = _restrict_qs(Device.objects.all(), request.user, "view").get(id=device_id)
            fiber_types_front = (
                device.frontports.filter(cable__type__in=ALL_FIBER_TYPES)
                .values_list("cable__type", flat=True)
                .distinct()
            )
            fiber_types_rear = (
                device.rearports.filter(cable__type__in=ALL_FIBER_TYPES)
                .values_list("cable__type", flat=True)
                .distinct()
            )
            raw_types = set(fiber_types_front) | set(fiber_types_rear)
            base_types = set()
            for t in raw_types:
                if t and t.startswith("smf"):
                    base_types.add("smf")
                elif t and t.startswith("mmf"):
                    base_types.add("mmf")

            # Also check hybrid FrontPort labels (configurable via PLUGINS_CONFIG)
            hybrid_map = get_hybrid_label_map()
            if hybrid_map:
                for label in device.frontports.filter(hybrid_label_q("label")).values_list("label", flat=True):
                    mapped = hybrid_map.get((label or "").strip().lower())
                    if mapped:
                        base_types.add(mapped)

            fiber_type = ",".join(sorted(base_types)) if base_types else None
            logger.debug(f"Fiber types for device_id {device_id}: {fiber_type}")
            return JsonResponse({"fiber_type": fiber_type})
        except (Device.DoesNotExist, ValueError, TypeError) as e:
            logger.error(f"Error retrieving fiber type for device ID {device_id}: {e}")
            return JsonResponse({"fiber_type": None}, status=404)


class ViewSavedSVGView(PermissionRequiredMixin, View):
    """View to display saved SVG visualization for a fiber path."""

    permission_required = ["dcim.view_cable"]
    template_name = "netbox_recommend_fiber_path/view_svg.html"

    def get(self, request, request_id):
        """Display saved SVG for a fiber path."""
        try:
            cables = (
                _restrict_qs(
                    Cable.objects.filter(custom_field_data__fiber_path_request_id=request_id),
                    request.user,
                    "view",
                )
                .order_by("custom_field_data__fiber_path_segment_order")
            )

            if not cables.exists():
                return render(
                    request,
                    self.template_name,
                    {
                        "error": f"No cables found for fiber path {request_id}",
                        "request_id": request_id,
                    },
                )

            first_cable = cables.first()
            last_cable = cables.last()
            svg_data = None
            raw_svg_data = None
            path_info = {}
            source_device_name = None
            dest_device_name = None

            first_cfd = getattr(first_cable, "custom_field_data", None) or {}
            if first_cfd:
                raw_svg_data = first_cfd.get("fiber_path_svg_data")
                svg_data = sanitize_svg(raw_svg_data) if raw_svg_data else None
                source_device_name = first_cfd.get("fiber_path_source_device")
                dest_device_name = first_cfd.get("fiber_path_dest_device")

                raw_sc = first_cfd.get("fiber_path_strand_count")
                try:
                    parsed_sc = int(raw_sc) if raw_sc is not None and raw_sc != "" else None
                except (TypeError, ValueError):
                    parsed_sc = None

                path_info = {
                    "request_id": first_cfd.get("fiber_path_request_id", request_id),
                    "strand_count": parsed_sc,
                    "path_length": first_cfd.get("fiber_path_length", cables.count()),
                    "fiber_path_svg_data": raw_svg_data,
                }

            # Resolve actual Device objects (NetBox 4.5+ compatible via a_terminations/b_terminations)
            dev_qs = _restrict_qs(Device.objects.all(), request.user, "view")
            source_device = dev_qs.filter(name=source_device_name).first() if source_device_name else None
            destination_device = dev_qs.filter(name=dest_device_name).first() if dest_device_name else None

            if not source_device and first_cable:
                first_devs = get_cable_termination_devices(first_cable)
                if first_devs:
                    source_device = first_devs[0]

            if not destination_device and last_cable:
                for dev in get_cable_termination_devices(last_cable):
                    if dev != source_device:
                        destination_device = dev
                        break

            source_label = source_device.name if source_device else (source_device_name or "Unknown")
            dest_label = destination_device.name if destination_device else (dest_device_name or "Unknown")

            context = {
                "request_id": request_id,
                "svg_data": svg_data,
                "path_info": path_info,
                "source_device": source_device,
                "destination_device": destination_device,
                "source_device_name": source_label,
                "dest_device_name": dest_label,
                "cable_count": cables.count(),
                "path_description": f"Fiber Path {request_id}: {source_label} to {dest_label}",
            }

            return render(request, self.template_name, context)

        except Exception as e:
            logger.error(f"Error viewing SVG for path {request_id}: {e}")
            return render(
                request,
                self.template_name,
                {
                    "error": f"Error loading fiber path: {str(e)}",
                    "request_id": request_id,
                },
            )


class UserSitePreferenceForm(forms.Form):
    """
    Form for managing user site preferences.
    """

    sites = forms.ModelMultipleChoiceField(
        queryset=Site.objects.all(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="Preferred Sites",
        help_text="Select the sites you want to see in device listings and recent paths. If none selected, all sites will be shown.",
    )

    def __init__(self, *args, **kwargs):
        user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)

        self.fields["sites"].queryset = _restrict_qs(Site.objects.all(), user, "view").order_by("name")

        if user and getattr(user, "is_authenticated", False):
            user_site_ids = UserSitePreference.objects.filter(user=user).values_list("site_id", flat=True)
            self.fields["sites"].initial = list(user_site_ids)


class SettingsView(PermissionRequiredMixin, View):
    """
    View for managing user-specific site preferences.
    """

    permission_required = ["dcim.view_site"]
    template_name = "netbox_recommend_fiber_path/settings.html"

    def get(self, request):
        form = UserSitePreferenceForm(user=request.user)

        current_sites = get_user_preferred_sites(request.user)
        has_preferences = UserSitePreference.objects.filter(user=request.user).exists()

        context = {
            "form": form,
            "current_sites": current_sites,
            "has_preferences": has_preferences,
            "total_sites": _restrict_qs(Site.objects.all(), request.user, "view").count(),
        }
        return render(request, self.template_name, context)

    def post(self, request):
        form = UserSitePreferenceForm(request.POST, user=request.user)

        if form.is_valid():
            selected_sites = form.cleaned_data["sites"]

            UserSitePreference.objects.filter(user=request.user).delete()
            for site in selected_sites:
                UserSitePreference.objects.create(user=request.user, site=site)

            if selected_sites:
                messages.success(
                    request,
                    f"Successfully updated site preferences. {len(selected_sites)} sites selected.",
                )
            else:
                messages.success(
                    request,
                    "Site preferences cleared. All sites will be shown.",
                )

            return redirect("plugins:netbox_recommend_fiber_path:settings")

        current_sites = get_user_preferred_sites(request.user)
        has_preferences = UserSitePreference.objects.filter(user=request.user).exists()

        context = {
            "form": form,
            "current_sites": current_sites,
            "has_preferences": has_preferences,
            "total_sites": _restrict_qs(Site.objects.all(), request.user, "view").count(),
        }
        return render(request, self.template_name, context)


class DocumentationView(PermissionRequiredMixin, View):
    """View displaying plugin documentation, usage guide, and reference info."""

    permission_required = []  # Readable by any logged-in user
    template_name = "netbox_recommend_fiber_path/documentation.html"

    def get(self, request):
        return render(request, self.template_name)
