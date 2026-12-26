#!/usr/bin/env python3
"""Convert Docker templates between unRAID (XML) and MOS (JSON).

    template_bridge.py to-mos    my-App.xml ...  -o OUTDIR
    template_bridge.py to-unraid App.json ...    -o OUTDIR
    template_bridge.py push      App.json        --url http://mos-host

Python 3.9+, standard library only. See README.md.
"""
import argparse
import html
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

# Top-level text fields that mean the same thing on both sides: (MOS, unRAID).
SIMPLE_FIELDS = [
    ("repo", "Repository"),
    ("registry", "Registry"),
    ("network", "Network"),
    ("custom_ip", "MyIP"),
    ("default_shell", "Shell"),
    ("extra_parameters", "ExtraParams"),
    ("post_parameters", "PostArgs"),
    ("cpu_set", "CPUset"),
    ("web_ui_url", "WebUI"),
    ("icon", "Icon"),
    ("project", "Project"),
    ("support", "Support"),
    ("donate", "DonateLink"),
    ("requires", "Requires"),
]
# Keys this tool writes to a MOS template. Any other key already present in the
# target file (gpus, no_autoupdate, architecture...) is carried over.
MOS_KEYS = {"name", "privileged", "category", "description", "paths", "ports",
            "variables", "devices", "labels"} | {mos for mos, _ in SIMPLE_FIELDS}
# Same for unRAID: elements this tool writes.
UNRAID_TAGS = {"Name", "Privileged", "Category", "Overview", "Config"} | {
    tag for _, tag in SIMPLE_FIELDS}
# Elements with no MOS counterpart that change how the container runs.
UNRAID_ONLY = ["ExtraNetworks", "TailscaleEnabled"]
# V1 leftovers and non-standard blocks that must not be copied back.
UNRAID_OBSOLETE = {"Networking", "Data", "Environment", "Labels", "PortMap", "Description",
                   "MyMAC", "Memory"}

# dockerMan sets these labels itself when it creates a container from a template
# (from its own id, <WebUI> and <Icon>). A copy among the template's labels would
# override them, and a wrong "managed" value makes dockerMan disown the container.
MANAGED_LABEL = "net.unraid.docker.managed"
DOCKERMAN_LABELS = {"net.unraid.docker.webui": "web_ui_url", "net.unraid.docker.icon": "icon"}

UNRAID_PATH_MODES = {"rw", "rw,slave", "rw,shared", "ro", "ro,slave", "ro,shared"}


class BridgeError(Exception):
    pass


# --------------------------------------------------------------------- helpers

ENTITY = re.compile(r"&(?:amp|lt|gt|quot|apos|#0?39);")


def decode(text):
    """unRAID encodes values once more before writing XML, so decode once more.

    Only XML entities count: html.unescape() would also damage a password
    such as "a&copy=1".
    """
    return ENTITY.sub(lambda match: html.unescape(match.group()), text or "")


def encode(text):
    """Inverse of decode(); ElementTree then adds the normal XML escaping."""
    return html.escape(str(text if text is not None else ""), quote=False)


def child_text(node, tag):
    found = node.find(tag)
    return decode(found.text).strip() if found is not None else ""


def plain_text(text):
    text = re.sub(r"(?i)<br\s*/?>|\[br\]", "\n", text)
    return re.sub(r"</?[a-zA-Z][^<>]*>|\[/?[bui]\]", "", text).strip()


def container_name(raw, warn):
    """unRAID removes whitespace from names; Docker rejects most other symbols."""
    name = re.sub(r"\s+", "", raw or "")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
        raise BridgeError(f"'{raw}' is not a valid container name; set one with --name")
    if name != raw:
        warn(f"name '{raw}' becomes '{name}'; use --name if the other machine calls it something else")
    return name


def is_true(value):
    return str(value).strip().lower() == "true"


# --------------------------------------------------------------------- mapping

class Mapping:
    """Translates machine-specific paths, networks and devices.

    The config lists, per machine, the local value of a shared logical key:
        {"machines": {"A": {"paths": {"appdata": "/mnt/x"}}, "B": {...}}}
    """

    def __init__(self, config=None, source=None, target=None):
        self.active = bool(source and target)
        self.tables = {"paths": [], "networks": [], "devices": []}
        if not self.active:
            return
        machines = (config or {}).get("machines", {})
        for name in (source, target):
            if name not in machines:
                raise BridgeError(f"machine '{name}' is not in the map file "
                                  f"(known: {', '.join(machines) or 'none'})")
        for kind, table in self.tables.items():
            src, dst = machines[source].get(kind, {}), machines[target].get(kind, {})
            table.extend((src[key], dst[key]) for key in src if key in dst)
            # Longest source first, so /mnt/user/media wins over /mnt/user.
            table.sort(key=lambda pair: len(pair[0]), reverse=True)

    def _prefix(self, kind, value):
        for src, dst in self.tables[kind]:
            src, dst = src.rstrip("/"), dst.rstrip("/")
            if value == src or value.startswith(src + "/"):
                return dst + value[len(src):], True
        return value, False

    def path(self, value, warn):
        mapped, hit = self._prefix("paths", value)
        if self.active and not hit and value.startswith("/mnt/"):
            warn(f"path {value} is not in the map; kept as is")
        return mapped

    def device(self, value, warn):
        mapped, hit = self._prefix("devices", value)
        if self.active and not hit and not value.startswith("/dev/dri"):
            warn(f"device {value} is not in the map; kept as is")
        return mapped

    def network(self, value, warn):
        for src, dst in self.tables["networks"]:
            if value == src:
                return dst
        if self.active and value not in ("", "bridge", "host", "none") \
                and not value.startswith("container:"):
            warn(f"network '{value}' is not in the map; kept as is")
        return value


# --------------------------------------------------------------- unRAID to MOS

def read_unraid_configs(root):
    """Return Config entries as dicts, also reading V1 and <PortMap> layouts."""
    configs = []
    for node in root.findall("Config"):
        item = {key: decode(value) for key, value in node.attrib.items()}
        item["Value"] = decode(node.text)
        item["Type"] = item.get("Type", "").capitalize()
        configs.append(item)

    def legacy(kind, items, target_tag, value_tag, mode_tag=None):
        for index, node in enumerate(items, 1):
            target = child_text(node, target_tag)
            if target and not any(c["Type"] == kind and c.get("Target") == target
                                  and (kind != "Port" or c.get("Mode", "tcp").lower()
                                       == (child_text(node, mode_tag) or "tcp").lower())
                                  for c in configs):
                configs.append({"Type": kind, "Name": f"{kind} {index}", "Target": target,
                                "Value": child_text(node, value_tag),
                                "Mode": child_text(node, mode_tag) if mode_tag else ""})

    if root.get("version") != "2":
        legacy("Port", root.findall("Networking/Publish/Port"), "ContainerPort", "HostPort", "Protocol")
        legacy("Path", root.findall("Data/Volume"), "ContainerDir", "HostDir", "Mode")
        legacy("Variable", root.findall("Environment/Variable"), "Name", "Value")
        legacy("Label", root.findall("Labels/Variable"), "Name", "Value")
    legacy("Port", root.findall("PortMap/Port"), "ContainerPort", "HostPort", "Protocol")
    return configs


def common_mos_fields(item):
    return {
        "description": plain_text(item.get("Description", "")) or None,
        "required": is_true(item.get("Required")),
        "mask": is_true(item.get("Mask")),
        "display": item.get("Display") or "always",
        "default": item.get("Default") or None,
    }


def unraid_to_mos(xml_text, mapping=None, name=None, base=None, scrub=False):
    """Return (MOS template dict, warnings)."""
    mapping = mapping or Mapping()
    warnings = []
    warn = warnings.append
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as error:
        raise BridgeError(f"not valid XML: {error}") from error
    if root.tag != "Container":
        raise BridgeError(f"expected a <Container> template, found <{root.tag}>")

    out = {"name": container_name(name or child_text(root, "Name"), warn)}
    for mos_key, tag in SIMPLE_FIELDS:
        out[mos_key] = child_text(root, tag) or None
    if not out["repo"]:
        raise BridgeError("template has no <Repository>")
    out["network"] = mapping.network(
        out["network"] or child_text(root, "Networking/Mode") or "bridge", warn)
    out["default_shell"] = out["default_shell"] or "sh"
    out["privileged"] = is_true(child_text(root, "Privileged"))
    out["category"] = list(dict.fromkeys(
        word for word in re.split(r"[\s:]+", child_text(root, "Category")) if word))
    out["description"] = plain_text(
        child_text(root, "Overview") or child_text(root, "Description"))

    extra = [out["extra_parameters"]] if out["extra_parameters"] else []
    for tag, flag in (("MyMAC", "--mac-address"), ("Memory", "--memory")):
        value = child_text(root, tag)
        if value and flag not in " ".join(extra):
            extra.append(f"{flag}={value}")
    for tag in UNRAID_ONLY:
        value = child_text(root, tag)
        if value and value.lower() != "false":
            warn(f"{tag} has no MOS equivalent and was left out")

    groups = {"paths": [], "ports": [], "variables": [], "devices": [], "labels": []}
    for item in read_unraid_configs(root):
        kind, target = item["Type"], item.get("Target", "")
        label = item.get("Name") or target
        fields = common_mos_fields(item)
        default = item.get("Default", "")
        if kind == "Variable" and "|" in default:
            default = default.split("|")[0]
        value = item["Value"] or default
        if scrub and fields["mask"]:
            value = fields["default"] = None

        if kind == "Variable":
            groups["variables"].append({"name": label, "key": target, "value": value or None, **fields})
            continue
        if kind == "Label":
            if target == MANAGED_LABEL:
                continue
            if target in DOCKERMAN_LABELS:
                out[DOCKERMAN_LABELS[target]] = value or out[DOCKERMAN_LABELS[target]]
                continue
            if value:
                groups["labels"].append({"name": label, "key": target, "value": value, **fields})
            else:
                warn(f"label '{target}' is empty; MOS rejects empty labels, so it was left out")
            continue
        if kind not in ("Path", "Port", "Device"):
            warn(f"skipped '{label}': unknown type '{kind}'")
            continue
        if not value:
            if not fields["required"]:
                warn(f"optional {kind.lower()} '{label}' has no host value and was left out")
                continue
            warn(f"required {kind.lower()} '{label}' has no host value; fill it in before creating")
            value = ""

        mode = item.get("Mode", "").lower()
        if kind == "Path":
            groups["paths"].append({
                "name": label, "host": mapping.path(value, warn) if value else "",
                "container": target, "mode": mode if mode in UNRAID_PATH_MODES else "rw", **fields})
        elif kind == "Port":
            groups["ports"].append({
                "name": label, "host": value, "container": target,
                "protocol": mode if mode in ("tcp", "udp") else "tcp", **fields})
        else:
            host, _, rest = value.partition(":")
            inside, _, rights = rest.partition(":")
            host = mapping.device(host, warn) if host else ""
            if rights:
                extra.append(f"--device={host}:{inside}:{rights}")
                warn(f"device '{label}' uses access rights '{rights}'; moved to extra_parameters")
            else:
                groups["devices"].append({
                    "name": label, "host": host, "container": inside or value, **fields})
    out["extra_parameters"] = " ".join(extra) or None
    out.update(groups)
    if not any(item["key"] == "TZ" for item in groups["variables"]) \
            and not re.search(r"(-e|--env)[ =]['\"]?TZ=", out["extra_parameters"] or ""):
        warn("no TZ variable: unRAID sets the time zone by itself, so check whether MOS does")

    for key, value in (base or {}).items():
        if key not in MOS_KEYS:
            out[key] = value
    return out, warnings


# --------------------------------------------------------------- MOS to unRAID

def mos_to_unraid(template, mapping=None, name=None, base=None, scrub=False):
    """Return (unRAID XML text, warnings). base is the previous XML text, if any."""
    mapping = mapping or Mapping()
    warnings = []
    warn = warnings.append
    if not isinstance(template, dict) or not template.get("repo"):
        raise BridgeError("not a MOS Docker template (no 'repo')")
    labels = []
    for item in filter(None, template.get("labels") or []):
        if item.get("key") in DOCKERMAN_LABELS:
            field = DOCKERMAN_LABELS[item["key"]]
            template = {**template, field: item.get("value") or template.get(field)}
        elif item.get("key") != MANAGED_LABEL:
            labels.append(item)
    base_root = ET.fromstring(base) if base else None
    # Texts the MOS file may lack, taken from the previous unRAID template.
    base_configs = {(c["Type"], c.get("Target"), c.get("Mode") if c["Type"] == "Port" else ""): c
                    for c in (read_unraid_configs(base_root) if base_root is not None else [])}

    root = ET.Element("Container", version="2")

    def add(tag, value):
        ET.SubElement(root, tag).text = encode(value)

    add("Name", container_name(name or template.get("name"), warn))
    for mos_key, tag in SIMPLE_FIELDS:
        value = template.get(mos_key) or ""
        if tag == "Network":
            value = mapping.network(value or "bridge", warn)
        elif tag == "Shell":
            value = "bash" if value.endswith("bash") else "sh"
        add(tag, value)
    add("Privileged", "true" if template.get("privileged") else "false")
    category = template.get("category") or []
    if base_root is not None and child_text(base_root, "Category"):
        add("Category", child_text(base_root, "Category"))
    else:
        add("Category", category if isinstance(category, str)
            else " ".join(word if ":" in word else word + ":" for word in category))
    add("Overview", template.get("description"))
    if template.get("gpus"):
        warn("gpus has no unRAID field; for NVIDIA add --runtime=nvidia to Extra Parameters")

    def config(kind, item, target, value, mode=""):
        old = base_configs.get((kind, str(target), mode if kind == "Port" else ""), {})
        mask = bool(item.get("mask"))
        default = item.get("default") or old.get("Default")
        if scrub and mask:
            value = default = None
        node = ET.SubElement(root, "Config", {
            "Name": encode(item.get("name") or target), "Target": encode(target),
            "Default": encode(default), "Mode": encode(mode),
            "Description": encode(item.get("description") or old.get("Description")), "Type": kind,
            "Display": encode(item.get("display") or old.get("Display") or "always"),
            "Required": "true" if item.get("required") else "false",
            "Mask": "true" if mask else "false"})
        node.text = encode(value)

    for item in filter(None, template.get("paths") or []):
        config("Path", item, item.get("container"),
               mapping.path(item.get("host") or "", warn), item.get("mode") or "rw")
    for item in filter(None, template.get("ports") or []):
        config("Port", item, item.get("container"), item.get("host"),
               item.get("protocol") or "tcp")
    for item in filter(None, template.get("variables") or []):
        config("Variable", item, item.get("key"), item.get("value"))
    for item in labels:
        config("Label", item, item.get("key"), item.get("value"))
    for item in filter(None, template.get("devices") or []):
        host = item.get("host")
        if not host and item.get("path"):
            host = item["path"]
            warn(f"device '{item.get('name')}' uses 'path'; MOS expects 'host'")
        inside = item.get("container") or host
        mapped = mapping.device(host or "", warn)
        config("Device", item, "", mapped if mapped == inside else f"{mapped}:{inside}")

    if base_root is not None:
        for node in base_root:
            if node.tag not in UNRAID_TAGS | UNRAID_OBSOLETE:
                root.append(node)
    ET.indent(root)
    return '<?xml version="1.0"?>\n' + ET.tostring(root, encoding="unicode") + "\n", warnings


# ------------------------------------------------------------------------ push

def missing_hosts(template):
    return [f"{kind}: {item.get('name')}" for kind in ("paths", "ports", "devices")
            for item in template.get(kind) or [] if item and not (item.get("host") and item.get("container"))]


def push(template, url, token, replace=False):
    """Create the container through the MOS API, which also saves its template."""
    problems = missing_hosts(template)
    if problems:
        raise BridgeError("fill in the host or container value first: " + ", ".join(problems))
    template = dict(template, name=container_name(template.get("name"), lambda _: None))
    api = url.rstrip("/") + "/api/v1/docker/mos"

    def call(method, path, body=None):
        request = urllib.request.Request(
            api + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=900) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")
            raise BridgeError(f"MOS answered {error.code}: {detail}") from error
        except urllib.error.URLError as error:
            raise BridgeError(f"cannot reach MOS: {error.reason}") from error

    installed = call("GET", "/templates").get("installed", [])
    names = [entry.get("name") if isinstance(entry, dict) else entry for entry in installed]
    if template["name"] in names and not replace:
        raise BridgeError(f"'{template['name']}' already exists on this machine; "
                          "--replace recreates the container")
    return call("POST", "/create", template)


# ------------------------------------------------------------------------- cli

def load_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except ValueError as error:
        raise BridgeError(f"{path}: not valid JSON: {error}") from error


def read_text(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def convert_file(source, args, mapping):
    to_mos = args.command == "to-mos"
    if to_mos:
        text = read_text(source)
        template, _ = unraid_to_mos(text, name=args.name)
        target = os.path.join(args.output, template["name"] + ".json")
    else:
        template = load_json(source)
        if not isinstance(template, dict):
            raise BridgeError("not a MOS Docker template")
        name = container_name(args.name or template.get("name"), lambda _: None)
        target = os.path.join(args.output, f"my-{name}.xml")

    exists = os.path.exists(target)
    if exists and not args.force:
        raise BridgeError(f"{target} already exists; --force updates it and keeps a .bak copy")
    options = {"mapping": mapping, "name": args.name, "scrub": args.scrub}
    if to_mos:
        base = load_json(target) if exists else None
        result, warnings = unraid_to_mos(text, base=base, **options)
        result = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    else:
        base = read_text(target) if exists else None
        result, warnings = mos_to_unraid(template, base=base, **options)

    os.makedirs(args.output, exist_ok=True)
    if exists:
        shutil.copy2(target, target + ".bak")
    # Templates can hold passwords, so new files are readable by the owner only.
    with open(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w",
              encoding="utf-8") as handle:
        handle.write(result)
    print(f"{source} -> {target}")
    for warning in warnings:
        print(f"  ! {warning}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for command, text in (("to-mos", "unRAID XML to MOS JSON"), ("to-unraid", "MOS JSON to unRAID XML")):
        sub = commands.add_parser(command, help=text)
        sub.add_argument("files", nargs="+")
        sub.add_argument("-o", "--output", required=True, help="output folder")
        sub.add_argument("--map", help="machine map file (see machines.example.json)")
        sub.add_argument("--from", dest="source", help="machine the template comes from")
        sub.add_argument("--to", dest="target", help="machine the template goes to")
        sub.add_argument("--name", help="container name to use (one file only)")
        sub.add_argument("--scrub", action="store_true",
                         help="remove masked values; use before committing to a public repo")
        sub.add_argument("--force", action="store_true", help="update existing files (keeps .bak)")
    sub = commands.add_parser("push", help="create the container on MOS through its API")
    sub.add_argument("files", nargs=1)
    sub.add_argument("--url", required=True, help="for example http://mos-host")
    sub.add_argument("--replace", action="store_true", help="recreate the container if it exists")
    args = parser.parse_args(argv)

    if args.command == "push":
        try:
            token = os.environ.get("MOS_TOKEN")
            if not token:
                raise BridgeError("set the MOS_TOKEN environment variable to an admin API token")
            result = push(load_json(args.files[0]), args.url, token, args.replace)
            print(result.get("message") or json.dumps(result))
            return 0
        except (BridgeError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

    if args.name and len(args.files) > 1:
        parser.error("--name works with one file only")
    if bool(args.source) != bool(args.target) or bool(args.map) != bool(args.source):
        parser.error("--map, --from and --to go together")
    failed = False
    try:
        mapping = Mapping(load_json(args.map) if args.map else None, args.source, args.target)
    except (BridgeError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    for source in args.files:
        try:
            convert_file(source, args, mapping)
        except (BridgeError, OSError, ET.ParseError) as error:
            print(f"error: {source}: {error}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
