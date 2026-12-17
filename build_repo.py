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
EXTERNAL_ZIPS_DIR = os.path.join(ROOT, "external-zips")
ADDONS = ["repository.stevetv", "plugin.video.stevetv", "plugin.program.stevetv.wizard"]
EXCLUDED_DIRS = {"__pycache__", ".git"}
EXCLUDED_EXTS = (".pyc", ".pyo")


def strip_xml_decl(text):
    text = text.lstrip("\ufeff")
    lines = [
        line
        for line in text.replace("\r\n", "\n").splitlines()
        if not line.strip().startswith("<?xml")
    ]
    return "\n".join(lines).strip()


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


def process_external_zips(addons_xml_chunks, root_zips):
    if not os.path.isdir(EXTERNAL_ZIPS_DIR):
        return

    for fname in sorted(os.listdir(EXTERNAL_ZIPS_DIR)):
        if not fname.endswith(".zip"):
            continue
        src_zip = os.path.join(EXTERNAL_ZIPS_DIR, fname)
        with zipfile.ZipFile(src_zip, "r") as zf:
            xml_candidates = [
                n for n in zf.namelist()
                if n.endswith("/addon.xml") and n.count("/") == 1
            ]
            if not xml_candidates:
                raise RuntimeError(f"No top-level <id>/addon.xml found in {fname}")
            xml_entry = xml_candidates[0]
            xml_raw = zf.read(xml_entry).decode("utf-8-sig")
            root = ET.fromstring(xml_raw)
            addon_id = root.attrib["id"]
            version = root.attrib["version"]

            addon_zips_dir = os.path.join(ZIPS_DIR, addon_id)
            os.makedirs(addon_zips_dir, exist_ok=True)

            zip_name = f"{addon_id}-{version}.zip"
            dest_zip = os.path.join(addon_zips_dir, zip_name)
            shutil.copy2(src_zip, dest_zip)

            with open(os.path.join(addon_zips_dir, "addon.xml"), "w", encoding="utf-8", newline="\n") as f:
                f.write(xml_raw.replace("\r\n", "\n"))

            prefix = f"{addon_id}/"
            for asset in ("icon.png", "fanart.jpg", "fanart.png"):
                entry = prefix + asset
                if entry in zf.namelist():
                    with open(os.path.join(addon_zips_dir, asset), "wb") as f:
                        f.write(zf.read(entry))

            if addon_id.startswith("repository."):
                shutil.copy2(src_zip, os.path.join(ROOT, zip_name))
                root_zips.append(zip_name)

            addons_xml_chunks.append(strip_xml_decl(xml_raw))
            print(f"Packaged external {addon_id} v{version} -> {os.path.relpath(dest_zip, ROOT)}")


def main():
    if os.path.exists(ZIPS_DIR):
        shutil.rmtree(ZIPS_DIR)
    os.makedirs(ZIPS_DIR, exist_ok=True)

    # Remove old root repository zip(s)
    for f in os.listdir(ROOT):
        if f.startswith("repository.") and f.endswith(".zip"):
            os.remove(os.path.join(ROOT, f))

    addons_xml_chunks = []
    root_zips = []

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

        if addon_id.startswith("repository."):
            shutil.copy2(dest_zip, os.path.join(ROOT, zip_name))
            root_zips.append(zip_name)

        with open(xml_path, "r", encoding="utf-8-sig") as f:
            addons_xml_chunks.append(strip_xml_decl(f.read()))
        print(f"Built {addon_id} v{version} -> {os.path.relpath(dest_zip, ROOT)}")

    process_external_zips(addons_xml_chunks, root_zips)

    addons_xml_content = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        "<addons>\n"
        + "\n".join(addons_xml_chunks)
        + "\n</addons>\n"
    )
    ET.fromstring(addons_xml_content)

    addons_xml_path = os.path.join(ZIPS_DIR, "addons.xml")
    with open(addons_xml_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(addons_xml_content)

    md5_hex = hashlib.md5(addons_xml_content.encode("utf-8")).hexdigest()
    with open(os.path.join(ZIPS_DIR, "addons.xml.md5"), "w", encoding="utf-8", newline="\n") as f:
        f.write(md5_hex)

    unique_root_zips = sorted(set(root_zips), key=lambda n: (0 if n.startswith("repository.stevetv-") else 1, n))
    links_html = "\n".join(
        f'    <li><a href="{name}">{name}</a></li>' for name in unique_root_zips
    )
    index_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>SteveTV Kodi Repository</title>
</head>
<body>
  <h1>SteveTV Kodi Repository</h1>
  <ul>
{links_html}
  </ul>
</body>
</html>
"""
    with open(os.path.join(ROOT, "index.html"), "w", encoding="utf-8", newline="\n") as f:
        f.write(index_html)

    print(f"Generated zips/addons.xml (md5: {md5_hex})")
    print(f"Updated index.html -> {', '.join(unique_root_zips)}")


if __name__ == "__main__":
    main()
