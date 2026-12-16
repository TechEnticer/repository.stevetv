#!/usr/bin/env python3
"""Build Kodi repository zips, addons.xml, addons.xml.md5, and root index.html."""
import hashlib
import os
import py_compile
import shutil
import xml.etree.ElementTree as ET
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
ZIPS_DIR = os.path.join(ROOT, "zips")
ADDONS = ["repository.stevetv", "plugin.video.stevetv"]
EXCLUDED_DIRS = {"__pycache__", ".git"}
EXCLUDED_EXTS = (".pyc", ".pyo")


def validate_addon(addon_dir):
    xml_path = os.path.join(addon_dir, "addon.xml")
    tree = ET.parse(xml_path)
    root = tree.getroot()
    addon_id = root.attrib["id"]
    version = root.attrib["version"]

    for dirpath, dirnames, filenames in os.walk(addon_dir):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDED_DIRS]
        for fname in filenames:
            fpath = os.path.join(dirpath, fname)
            if fname.endswith(".py"):
                py_compile.compile(fpath, doraise=True)
            elif fname.endswith(".xml"):
                ET.parse(fpath)

    return addon_id, version, xml_path


def build_zip(addon_id, version, src_dir, dest_zip):
    os.makedirs(os.path.dirname(dest_zip), exist_ok=True)
    with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(src_dir):
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
            for fname in sorted(filenames):
                if fname.endswith(EXCLUDED_EXTS) or fname == ".DS_Store":
                    continue
                full_path = os.path.join(dirpath, fname)
                rel_path = os.path.relpath(full_path, ROOT)
                zf.write(full_path, rel_path)


def main():
    if os.path.exists(ZIPS_DIR):
        shutil.rmtree(ZIPS_DIR)
    os.makedirs(ZIPS_DIR, exist_ok=True)

    # Remove old root repository zip(s)
    for f in os.listdir(ROOT):
        if f.startswith("repository.stevetv-") and f.endswith(".zip"):
            os.remove(os.path.join(ROOT, f))

    addons_xml_chunks = []
    repo_zip_name = None

    for addon in ADDONS:
        src_dir = os.path.join(ROOT, addon)
        addon_id, version, xml_path = validate_addon(src_dir)
        zip_name = f"{addon_id}-{version}.zip"
        addon_zips_dir = os.path.join(ZIPS_DIR, addon_id)
        dest_zip = os.path.join(addon_zips_dir, zip_name)

        build_zip(addon_id, version, src_dir, dest_zip)
        shutil.copy2(xml_path, os.path.join(addon_zips_dir, "addon.xml"))
        icon_src = os.path.join(src_dir, "icon.png")
        if os.path.exists(icon_src):
            shutil.copy2(icon_src, os.path.join(addon_zips_dir, "icon.png"))

        if addon_id == "repository.stevetv":
            repo_zip_name = zip_name
            shutil.copy2(dest_zip, os.path.join(ROOT, zip_name))

        with open(xml_path, "r", encoding="utf-8") as f:
            lines = [
                line for line in f.read().splitlines()
                if not line.strip().startswith("<?xml")
            ]
        addons_xml_chunks.append("\n".join(lines).strip())
        print(f"Built {addon_id} v{version} -> {os.path.relpath(dest_zip, ROOT)}")

    addons_xml_content = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        "<addons>\n"
        + "\n".join(addons_xml_chunks)
        + "\n</addons>\n"
    )
    addons_xml_path = os.path.join(ZIPS_DIR, "addons.xml")
    with open(addons_xml_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(addons_xml_content)

    md5_hex = hashlib.md5(addons_xml_content.encode("utf-8")).hexdigest()
    with open(os.path.join(ZIPS_DIR, "addons.xml.md5"), "w", encoding="utf-8", newline="\n") as f:
        f.write(md5_hex)

    index_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>SteveTV Kodi Repository</title>
</head>
<body>
  <h1>SteveTV Kodi Repository</h1>
  <ul>
    <li><a href="{repo_zip_name}">{repo_zip_name}</a></li>
  </ul>
</body>
</html>
"""
    with open(os.path.join(ROOT, "index.html"), "w", encoding="utf-8", newline="\n") as f:
        f.write(index_html)

    print(f"Generated zips/addons.xml (md5: {md5_hex})")
    print(f"Updated index.html -> {repo_zip_name}")


if __name__ == "__main__":
    main()
