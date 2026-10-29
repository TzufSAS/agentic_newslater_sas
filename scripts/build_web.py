"""Generate the subscription site's derived files from web/site.yaml and topics.yaml.

    uv run python scripts/build_web.py          # (re)write the generated files
    uv run python scripts/build_web.py --check  # exit 1 listing stale files; writes nothing

Generated (commit them, never edit them by hand):
  web/public/config.js    (served) Firebase web config, SDK version and DOMAIN_SHA256, the SHA-256
                          of the company email domain: the page compares hashes, so the domain
                          itself is never served to browsers.
  web/public/topics.json  (served) the subscribable groups and their sub-topics, taxonomy order. A
                          group may carry "note_he"; a source filter group (include_source, e.g.
                          GitHub) carries "filter": true and "include_source", with "topics": [].
  web/firestore.rules     web/firestore.rules.tmpl with the domain regex, the allowed topic ids and
                          the source filter ids (a subscription needs at least one other id).

Exit codes: 0 ok, 1 stale files (--check), 2 invalid input.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:  # `python scripts/build_web.py` puts scripts/ first, not the repo
    sys.path.insert(0, str(REPO_ROOT))

from digest.topics import Taxonomy, load_taxonomy  # noqa: E402

# Paths relative to the repository root.
SITE_YAML = Path("web/site.yaml")
TOPICS_YAML = Path("topics.yaml")
RULES_TEMPLATE = Path("web/firestore.rules.tmpl")
CONFIG_JS = Path("web/public/config.js")
TOPICS_JSON = Path("web/public/topics.json")
RULES = Path("web/firestore.rules")
SERVED = (CONFIG_JS, TOPICS_JSON)  # must never contain the domain

FIREBASE_KEYS = ("apiKey", "authDomain", "projectId", "storageBucket", "messagingSenderId", "appId")
SITE_KEYS = ("domain", "hosting_site", "sdk_version", "firebase")

_DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")  # as digest.topics; safe inside a quoted rules string
_CONFIG_VALUE = re.compile(r"^[A-Za-z0-9:._-]+$")

TEMPLATE_NOTE = "//!"  # template-only comment lines, dropped from the generated rules
PLACEHOLDERS = ("{{HEADER}}", "{{DOMAIN_REGEX}}", "{{ALLOWED_IDS}}", "{{FILTER_IDS}}")


class BuildError(Exception):
    """Invalid input (site.yaml, topics.yaml or the rules template)."""


@dataclass(frozen=True)
class Site:
    domain: str  # lower-case
    hosting_site: str
    sdk_version: str
    firebase: dict[str, str]  # FIREBASE_KEYS order


def load_site(path: Path) -> Site:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        raise BuildError(f"cannot read {path}: {e}") from e
    if not isinstance(data, dict):
        raise BuildError(f"{path}: top level must be a mapping")
    missing = [k for k in SITE_KEYS if k not in data]
    unknown = sorted(str(k) for k in data if k not in SITE_KEYS)
    if missing or unknown:
        raise BuildError(f"{path}: missing keys {missing}, unknown keys {unknown}; expected {list(SITE_KEYS)}")

    domain = data["domain"]
    if not isinstance(domain, str) or not _DOMAIN.match(domain.lower()):
        raise BuildError(f"{path}: domain must be a domain name like example.com")
    for key in ("hosting_site", "sdk_version"):
        if not isinstance(data[key], str) or not data[key]:
            raise BuildError(f"{path}: {key} must be a non-empty string (quote it)")
    if not _VERSION.match(data["sdk_version"]):
        raise BuildError(f"{path}: sdk_version must look like \"12.18.0\"")

    fb = data["firebase"]
    if not isinstance(fb, dict) or set(fb) != set(FIREBASE_KEYS):
        raise BuildError(f"{path}: firebase must have exactly the keys {list(FIREBASE_KEYS)}")
    for key in FIREBASE_KEYS:
        if not isinstance(fb[key], str) or not _CONFIG_VALUE.match(fb[key]):
            raise BuildError(f"{path}: firebase.{key} must be a non-empty string of [A-Za-z0-9:._-]")
    return Site(
        domain=domain.lower(),
        hosting_site=data["hosting_site"],
        sdk_version=data["sdk_version"],
        firebase={k: fb[k] for k in FIREBASE_KEYS},
    )


def domain_sha256(domain: str) -> str:
    """What the page compares the lower-cased domain part of an address against."""
    return hashlib.sha256(domain.lower().encode("ascii")).hexdigest()


def domain_regex(domain: str) -> str:
    """RE2 pattern for a whole lower-cased address at exactly this domain (no subdomains).

    Backslash-free ('[.]' for a dot), so it means the same as a Firestore rules string literal.
    """
    return "^[^@[:space:]]+@" + domain.lower().replace(".", "[.]") + "$"


def _checked(ids: set[str]) -> list[str]:
    bad = sorted(i for i in ids if not _ID.match(i))
    if bad:  # load_taxonomy already enforces this; the ids go into a quoted rules string
        raise BuildError(f"invalid topic ids: {bad}")
    return sorted(ids)


def allowed_ids(taxonomy: Taxonomy) -> list[str]:
    """Ids a subscriber may store: subscribable group ids (source filter groups included), all
    sub-topic ids, retired ids. Sorted."""
    ids = {g.id for g in taxonomy.groups if g.subscribable}
    ids.update(taxonomy.topic_ids)
    ids.update(taxonomy.retired)
    return _checked(ids)


def filter_ids(taxonomy: Taxonomy) -> list[str]:
    """The allowed ids that choose no subject: source filter group ids and retired ids mapped to
    one. A subscription must hold at least one id outside this list. Sorted."""
    ids = {g.id for g in taxonomy.filter_groups}
    ids.update(old for old, new in taxonomy.retired.items() if new in ids)
    return _checked(ids)


def render_config_js(site: Site) -> str:
    return (
        f"// Generated by scripts/build_web.py from {SITE_YAML.as_posix()} — do not edit.\n"
        f"export const FIREBASE_CONFIG = {json.dumps(site.firebase, indent=2)};\n"
        f"export const SDK_VERSION = {json.dumps(site.sdk_version)};\n"
        f"export const DOMAIN_SHA256 = {json.dumps(domain_sha256(site.domain))};\n"
    )


def _group_json(g) -> dict:
    data: dict = {"id": g.id, "label": g.label, "label_he": g.label_he}
    if g.note_he:
        data["note_he"] = g.note_he
    if g.is_filter:  # a source filter: one checkbox on the page, never "a topic" by itself
        data["filter"] = True
        data["include_source"] = g.include_source
    data["topics"] = [{"id": t.id, "label": t.label, "label_he": t.label_he} for t in g.topics]
    return data


def render_topics_json(taxonomy: Taxonomy) -> str:
    data = {
        "version": taxonomy.version,
        "groups": [_group_json(g) for g in taxonomy.groups if g.subscribable],
    }
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def render_rules(template: str, site: Site, taxonomy: Taxonomy) -> str:
    lines = [ln for ln in template.splitlines() if not ln.lstrip().startswith(TEMPLATE_NOTE)]
    text = "\n".join(lines) + "\n"
    for placeholder in PLACEHOLDERS:
        if text.count(placeholder) != 1:
            raise BuildError(f"{RULES_TEMPLATE}: {placeholder} must appear exactly once")
    header = (
        f"// Generated by scripts/build_web.py from {RULES_TEMPLATE.as_posix()}, "
        f"{SITE_YAML.as_posix()} and {TOPICS_YAML.as_posix()} — do not edit."
    )
    indent = re.search(r"^([ \t]*)\{\{ALLOWED_IDS\}\}", text, re.MULTILINE)
    if indent is None:
        raise BuildError(f"{RULES_TEMPLATE}: {{{{ALLOWED_IDS}}}} must start its own line")
    ids = (",\n" + indent.group(1)).join(f"'{i}'" for i in allowed_ids(taxonomy))
    filters = ", ".join(f"'{i}'" for i in filter_ids(taxonomy))  # an inline list: [{{FILTER_IDS}}]
    text = (
        text.replace("{{HEADER}}", header)
        .replace("{{DOMAIN_REGEX}}", f"'{domain_regex(site.domain)}'")
        .replace("{{ALLOWED_IDS}}", ids)
        .replace("{{FILTER_IDS}}", filters)
    )
    if "{{" in text:
        raise BuildError(f"{RULES_TEMPLATE}: unknown placeholder near {text[text.index('{{'):][:40]!r}")
    return text


def build(root: Path) -> dict[Path, str]:
    """The generated files' contents, by path relative to ``root``. Raises BuildError/ValueError."""
    site = load_site(root / SITE_YAML)
    taxonomy = load_taxonomy(root / TOPICS_YAML)  # ValueError on an invalid taxonomy
    try:
        template = (root / RULES_TEMPLATE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise BuildError(f"cannot read {RULES_TEMPLATE}: {e}") from e
    files = {
        CONFIG_JS: render_config_js(site),
        TOPICS_JSON: render_topics_json(taxonomy),
        RULES: render_rules(template, site, taxonomy),
    }
    for path in SERVED:  # product rule: the domain is never served
        if site.domain in files[path].lower():
            raise BuildError(f"{path} would contain the company email domain; it is served to browsers")
    return files


def stale_files(root: Path, files: dict[Path, str]) -> list[Path]:
    stale = []
    for rel, content in files.items():
        try:
            current = (root / rel).read_bytes()
        except FileNotFoundError:
            current = None
        if current != content.encode("utf-8"):
            stale.append(rel)
    return stale


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate web/public/config.js, web/public/topics.json and web/firestore.rules "
        "from web/site.yaml, topics.yaml and web/firestore.rules.tmpl."
    )
    parser.add_argument("--check", action="store_true", help="exit 1 if any generated file is stale; write nothing")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root (default: this script's repository)")
    args = parser.parse_args(argv)
    root: Path = args.root

    try:
        files = build(root)
    except (BuildError, ValueError) as e:
        print(f"build_web: error: {e}", file=sys.stderr)
        return 2

    stale = stale_files(root, files)
    if args.check:
        if stale:
            print("build_web: stale generated files (run `uv run python scripts/build_web.py`):", file=sys.stderr)
            for rel in stale:
                print(f"  {rel.as_posix()}", file=sys.stderr)
            return 1
        print(f"build_web: {len(files)} generated files are up to date")
        return 0

    for rel in stale:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(files[rel], encoding="utf-8", newline="\n")
        print(f"build_web: wrote {rel.as_posix()}")
    if not stale:
        print(f"build_web: {len(files)} generated files are up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
