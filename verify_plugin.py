#!/usr/bin/env python3
"""
Plugin Verification Script

This script verifies that the NetBox Recommended Fiber Path plugin is properly structured
and that all Python files have valid syntax. It can be run independently of NetBox
to ensure the plugin will load correctly.
"""

import ast
import os
import sys
from pathlib import Path


def check_python_syntax(filepath):
    """Check if a Python file has valid syntax."""
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            content = f.read()
        
        ast.parse(content)
        return True, None
    except SyntaxError as e:
        return False, f"Syntax error: {e}"
    except Exception as e:
        return False, f"Error reading file: {e}"


def check_plugin_structure():
    """Verify the plugin directory structure."""
    base_dir = Path(__file__).parent
    plugin_dir = base_dir / 'netbox_recommend_fiber_path'
    
    required_files = [
        '__init__.py',
        'models.py', 
        'views.py',
        'utils.py',
        'urls.py',
        'navigation.py'
    ]
    
    required_dirs = [
        'templates/netbox_recommend_fiber_path'
    ]
    
    print("📁 Checking plugin directory structure...")
    
    # Check plugin directory exists
    if not plugin_dir.exists():
        print(f"❌ Plugin directory not found: {plugin_dir}")
        return False
    
    # Check required files
    missing_files = []
    for filename in required_files:
        filepath = plugin_dir / filename
        if not filepath.exists():
            missing_files.append(filename)
        else:
            print(f"✓ Found {filename}")
    
    if missing_files:
        print(f"❌ Missing required files: {missing_files}")
        return False
    
    # Check required directories
    for dirname in required_dirs:
        dirpath = plugin_dir / dirname
        if not dirpath.exists():
            print(f"❌ Missing directory: {dirname}")
            return False
        else:
            print(f"✓ Found directory: {dirname}")
    
    return True


def check_python_files():
    """Check syntax of all Python files in the plugin."""
    base_dir = Path(__file__).parent
    plugin_dir = base_dir / 'netbox_recommend_fiber_path'
    
    print("\n🐍 Checking Python file syntax...")
    
    python_files = list(plugin_dir.glob('**/*.py'))
    
    syntax_errors = []
    for filepath in python_files:
        relative_path = filepath.relative_to(base_dir)
        valid, error = check_python_syntax(filepath)
        
        if valid:
            print(f"✓ {relative_path}")
        else:
            print(f"❌ {relative_path}: {error}")
            syntax_errors.append((relative_path, error))
    
    return len(syntax_errors) == 0, syntax_errors


def check_configuration_files():
    """Check configuration files."""
    base_dir = Path(__file__).parent
    
    print("\n⚙️  Checking configuration files...")
    
    config_files = [
        'setup.py',
        'pyproject.toml',
        'MANIFEST.in'
    ]
    
    for filename in config_files:
        filepath = base_dir / filename
        if filepath.exists():
            print(f"✓ Found {filename}")
            
            # Check syntax if it's a Python file
            if filename.endswith('.py'):
                valid, error = check_python_syntax(filepath)
                if valid:
                    print(f"  ✓ Valid Python syntax")
                else:
                    print(f"  ❌ Syntax error: {error}")
                    return False
        else:
            print(f"⚠️  Optional file missing: {filename}")
    
    return True


def check_documentation():
    """Check that documentation files exist."""
    base_dir = Path(__file__).parent
    
    print("\n📚 Checking documentation...")
    
    doc_files = [
        'README.md',
        'TECHNICAL_DOCUMENTATION.md',
        'USER_GUIDE.md',
        'CONTRIBUTING.md'
    ]
    
    for filename in doc_files:
        filepath = base_dir / filename
        if filepath.exists():
            size = filepath.stat().st_size
            print(f"✓ Found {filename} ({size:,} bytes)")
        else:
            print(f"❌ Missing: {filename}")
    
    return True


def main():
    """Run all verification checks."""
    print("🔍 NetBox Recommend Fiber Path Plugin Verification")
    print("=" * 60)
    
    success = True
    
    # Check directory structure
    if not check_plugin_structure():
        success = False
    
    # Check Python syntax
    syntax_ok, syntax_errors = check_python_files()
    if not syntax_ok:
        success = False
        print(f"\n❌ Found {len(syntax_errors)} syntax errors:")
        for filepath, error in syntax_errors:
            print(f"  {filepath}: {error}")
    
    # Check configuration files
    if not check_configuration_files():
        success = False
    
    # Check documentation
    check_documentation()
    
    print("\n" + "=" * 60)
    
    if success:
        print("🎉 Plugin verification successful!")
        print("✓ All required files present")
        print("✓ No syntax errors found")
        print("✓ Plugin structure is valid")
        print()
        print("The plugin should load correctly in NetBox.")
        print("Next steps:")
        print("1. Install in NetBox using: pip install -e .")
        print("2. Add 'netbox_recommend_fiber_path' to PLUGINS in configuration.py")
        print("3. Run: python manage.py migrate")
        print("4. Run: python manage.py shell")
        print("5. Execute: from netbox_recommend_fiber_path.models import create_custom_fields; create_custom_fields()")
        print("6. Restart NetBox")
        return 0
    else:
        print("❌ Plugin verification failed!")
        print("Please fix the issues above before installing in NetBox.")
        return 1


if __name__ == '__main__':
    sys.exit(main())