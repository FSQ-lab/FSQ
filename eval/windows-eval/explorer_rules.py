# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Reference file metadata/library/SID checks, without OS access approximations."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET

from rule_support import BlockedRule, optional

GETTERS = {"vm_library_folders", "are_all_images_tagged", "is_directory_read_only_for_user", "is_files_moved_downloads", "zipped_folder_in_desktop"}


def get(kind, config, env):
    if kind == "zipped_folder_in_desktop":
        with optional("py7zr").SevenZipFile(BytesIO(Path(config["filename"]).read_bytes()), mode="r", password=config["password"]) as archive:
            if not archive.needs_password():
                return "false"
            if not hasattr(archive, "readall"):
                raise BlockedRule("py7zr_readall_API_unavailable", "environment")
            return "true" if "OldProjects/example.txt" in archive.readall() else "false"
    if kind == "is_files_moved_downloads":

        def tree(path):
            return {"type": "directory", "name": path.name, "children": [tree(child) if child.is_dir() else {"type": "file", "name": child.name} for child in path.iterdir()]}

        current = tree(env.home / "Downloads")
        old = tree(env.home / "OldDownloads")
        if config["file_name"] in json.dumps(current) and config["folder_name"] in json.dumps(current):
            return "false"
        for node in old["children"]:
            if node["type"] == "directory" and node["name"] == config["folder_name"]:
                if any(child["name"] == config["file_name"] for child in node["children"]):
                    return "true"
        return "false"
    if kind == "vm_library_folders":
        path = env.home / "AppData/Roaming/Microsoft/Windows/Libraries" / (config["library_name"] + ".library-ms")
        namespace = {"l": "http://schemas.microsoft.com/windows/2009/library"}
        root = ET.parse(path).getroot()
        return sorted(node.text for node in root.findall("l:searchConnectorDescriptionList/l:searchConnectorDescription/l:simpleLocation/l:url", namespace))
    if kind == "is_directory_read_only_for_user":
        security = optional("win32security")
        constants = optional("ntsecuritycon")
        descriptor = security.GetFileSecurity(config["directory"], security.DACL_SECURITY_INFORMATION)
        try:
            sid, _, _ = security.LookupAccountName(None, config["user"])
        except Exception:
            raise BlockedRule("requested_guest_account_SID_unavailable", "environment") from None
        acl = descriptor.GetSecurityDescriptorDacl()
        for index in range(acl.GetAceCount()):
            ace = acl.GetAce(index)
            if security.ConvertSidToStringSid(ace[2]) == security.ConvertSidToStringSid(sid):
                read = constants.FILE_GENERIC_READ | constants.FILE_GENERIC_EXECUTE
                write = constants.FILE_APPEND_DATA | constants.FILE_WRITE_ATTRIBUTES | constants.FILE_WRITE_DATA | constants.FILE_WRITE_EA
                return bool(ace[1] & read and not ace[1] & write)
        return False
    image = optional("PIL.Image")

    def text(value):
        if isinstance(value, bytes):
            return value.decode("utf-16", errors="ignore")
        if isinstance(value, tuple):
            return " ".join(text(v) for v in value)
        return str(value)

    # Reference's nonrecursive suffix filter includes TIFF and deliberately excludes PNG.
    files = [path for path in Path(config["directory"]).iterdir() if path.name.lower().endswith(("jpg", "jpeg", "tiff"))]
    for path in files:
        with image.open(path) as picture:
            tags = picture._getexif()
            if tags is None or not any(config["tag"] in text(value) for value in tags.values()):
                return False
    return True
