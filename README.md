# 🔌 NetBox Recommend Fiber Path Plugin

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![NetBox](https://img.shields.io/badge/NetBox-4.x-blue)](https://netbox.dev/)

> **A pathfinding and visualization tool for NetBox that automates the discovery of fiber optic routes between network devices and Optical Distribution Frames (ODFs).**

---

## 📋 Table of Contents

- [Key Features](#-key-features)
- [Prerequisites](#-prerequisites)
- [Installation](#-installation)
- [Configuration](#️-configuration)
- [Setup & Usage](#-setup--usage)
- [Troubleshooting](#-troubleshooting)
- [Documentation](#-documentation)
- [Contributing](#-contributing)
- [License](#-license)

---

## ✨ Key Features

### 🧠 Intelligent Pathfinding
- **BFS Algorithm**: Calculates the shortest path between switches and/or ODFs (automatically resolving nearby ODFs for switch endpoints)
- **Redundancy**: Capable of calculating two distinct, non-overlapping paths (excluding both intermediate ODFs and used ports) for critical links
- **Fiber Validation**: Strict enforcement of Fiber Type (Single Mode vs. Multimode, including sub-types such as `smf-os2`, `mmf-om3`, `mmf-om4`, and hybrid ODF port labels) across the entire path

### 🔗 Advanced Connectivity Logic
- **Physical**: Follows existing RearPort-to-RearPort trunk cabling with verified port-mapping positions (`PortMapping` on NetBox 4.5+)
- **Location-Based**: Automatically connects ODFs in the same Rack, Room (via `rack_room_number`), or Location
- **Virtual Grouping**: Connects ODFs sharing matching Tags (e.g., `fiber-ring-a`) regardless of location

### 📊 Visualization & Automation
- **SVG Diagrams**: Generates responsive NetBox-style cable trace SVG diagrams with dark mode support, clickable device/port/cable links, and Simplex/Duplex fan-out rendering
- **Cable Automation**: One-click transactional generation of NetBox Cable objects for the calculated path, including end-device patch cables while respecting existing backbone trunks

### 👤 User Customization
- **Site Filtering**: Configure personal preferences to filter device dropdowns and recent paths to specific sites
- **History Tracking**: Tracks saved fiber paths and renders stored SVG visualizations on the dashboard

---

## 📦 Prerequisites

| Requirement | Version |
|------------|---------|
| **NetBox** | 4.0+ (Tested on 4.5.x) |
| **Python** | 3.12+ |
| **Device Roles** | Must have a Device Role with slug `odf` |

---

## 🚀 Installation

### Option 1: Git Install (Recommended)

1. **Activate the NetBox virtual environment:**
   ```bash
   source /opt/netbox/venv/bin/activate
   ```

2. **Clone the repository:**
   ```bash
   cd /opt/netbox
   git clone https://github.com/PavoHome/Netbox-Recommended-Fiber-Path.git
   ```

3. **Install the plugin:**
   ```bash
   cd Netbox-Recommended-Fiber-Path
   pip install .
   ```

### Option 2: Editable / Development Install

```bash
source /opt/netbox/venv/bin/activate
cd /opt/netbox/Netbox-Recommended-Fiber-Path
pip install -e .
```

---

## ⚙️ Configuration

### 1. Enable Plugin

Edit your NetBox configuration file (typically `/opt/netbox/netbox/netbox/configuration.py`):

```python
PLUGINS = [
    'netbox_recommend_fiber_path',
]

PLUGINS_CONFIG = {
    'netbox_recommend_fiber_path': {
        # Optional: FrontPort labels recognized on hybrid ODFs with untyped RearPort cables
        'hybrid_port_labels': {
            'smf': ['Singlemode', 'Singelmode'],
            'mmf': ['Multimode'],
        },
    }
}
```

### 2. Run Migrations

This plugin creates a database table for User Site Preferences:

```bash
python3 /opt/netbox/netbox/manage.py migrate
```

### 3. Initialize Custom Fields

> **⚠️ Crucial Step**: This plugin relies on specific Custom Fields (`fiber_path_request_id`, `rack_room_number`, etc.). These are not created by standard migrations.

Run the initialization script manually via the NetBox shell:

```bash
python3 /opt/netbox/netbox/manage.py shell
```

Paste the following into the shell:

```python
from netbox_recommend_fiber_path.models import create_custom_fields
create_custom_fields()
exit()
```

### 4. Restart NetBox

```bash
sudo systemctl restart netbox
```

---

## 🎯 Setup & Usage

### Preparing Your Data

For optimal pathfinding results, ensure:

| Component | Requirement |
|-----------|-------------|
| **ODF Roles** | Patch panels/ODFs must have a Role with slug `odf` |
| **Fiber Types** | Existing cables must have a defined type (e.g., `smf`, `smf-os2`, `mmf`, `mmf-om3`) or hybrid FrontPort labels configured in `PLUGINS_CONFIG` |
| **Connectivity** | Configure one or more methods below |

#### Connectivity Options:

1. **Same Rack**: Place ODFs in the same Rack for automatic connectivity
2. **Same Room**: Add a value to the `Room Number` (`rack_room_number`) custom field on their Racks
3. **Logical Tags**: Assign the same Tag to ODFs (e.g., for campus-wide connections)

---

### Finding a Path

1. Navigate to **Fiber Paths** → **Fiber Path Recommender**
2. Select your **Source Device** (Switch or ODF) and **Destination Device** (Switch or ODF)
3. Choose **Fiber Type** (SM/MM) and **Strand Count** (Simplex/Duplex)
4. Click **Find Path**
5. Review the SVG visualization (and optionally select connected switch ports)
6. Click **Save Path** to generate cable records in NetBox

---

## 🔧 Troubleshooting

<table>
<tr>
<td><strong>Issue</strong></td>
<td><strong>Solution</strong></td>
</tr>
<tr>
<td>❌ "No path found"</td>
<td>
  • Ensure ODFs have available Front Ports (2 adjacent free ports for Duplex)<br>
  • Verify RearPort cables have the correct Fiber Type assigned (or hybrid FrontPort labels configured)<br>
  • Check connectivity configuration (Rack/Room/Tags) and increase Max Jumps if needed
</td>
</tr>
<tr>
<td>❌ "ModuleNotFoundError: No module named 'svgwrite'"</td>
<td>Run: <code>pip install svgwrite</code> inside the NetBox virtual environment</td>
</tr>
<tr>
<td>❌ Custom fields not working</td>
<td>Ensure you ran the <code>create_custom_fields()</code> script in Step 3 of Configuration</td>
</tr>
</table>

---

## 📖 Documentation

- **[User Guide](USER_GUIDE.md)** — Detailed walkthroughs and common deployment scenarios
- **[Technical Documentation](TECHNICAL_DOCUMENTATION.md)** — Architecture, algorithms, and developer reference

---

## 🤝 Contributing

Pull requests are welcome! Please ensure you have read [CONTRIBUTING.md](CONTRIBUTING.md).

---

## 📄 License

This project is licensed under the **MIT License** — see the [LICENSE](LICENSE) file for details.
