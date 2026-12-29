"""Owner-only structural plan. No platform, transport or release operation."""
import argparse
import json
import os
from pathlib import Path
import re

from .data_inventory77 import (Blocked, checked, encode, identity, inventory,
                               local_path, require, small_file)
from .data_policy77 import PROFILES, evaluate, policy_digest, refused


_FLAGS = {"platform_checked": False, "release_granted": False}
_CHECKS = ["recheck_closed_snapshot_before_rows", "verify_nonempty_targets",
           "verify_opening_and_period", "verify_ranges_and_calculations", "independent_owner_review"]
_FORMAT = 1


def _unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate_key")
        result[key] = value
    return result


def _json(raw):
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_reject_constant)


def _reject_constant(_):
    raise Blocked("invalid_json")


def _visible(inv):
    return sorted(key for key, field in inv["fields"].items()
                  if field["object"] != "1SUSERS" and field["semantic"] not in ("container", "empty"))


def _aliases(inv):
    keys = sorted(key for key, obj in inv["objects"].items()
                  if key != "1SUSERS" and not obj.get("exclude_only"))
    return {key: f"entity{i}" for i, key in enumerate(keys, 1)}


def preview(inv):
    """Construct a candidate using ordinals, never MD or DD display strings."""
    aliases = _aliases(inv)
    fields = []
    for i, key in enumerate(_visible(inv), 1):
        field = inv["fields"][key]
        fields.append(dict(name=f"field{i}", entity=aliases[field["object"]], type=field["semantic"],
                           size=field["size"], precision=field["precision"],
                           targets=sorted(aliases[t] for t in field["targets"])))
    return {"entities": list(aliases.values()), "fields": fields}


def validate_preview(raw, inv):
    """Check the exact bytes intended for disk, including all edges, against local facts."""
    require(type(raw) is bytes and len(raw) <= 8 * 1024**2, "preview_size")
    doc = _json(raw.decode("utf-8"))
    require(encode(doc) == raw and isinstance(doc, dict) and set(doc) == {"entities", "fields"},
            "preview_keys")
    entities, fields = doc["entities"], doc["fields"]
    aliases = _aliases(inv)
    keys = _visible(inv)
    require(entities == list(aliases.values()) and 1 <= len(entities) <= 10000 and
            all(re.fullmatch(r"entity[1-9][0-9]{0,4}", e) for e in entities), "preview_entities")
    require(isinstance(fields, list) and 1 <= len(fields) == len(keys) <= 50000, "preview_count")
    for i, (field, key) in enumerate(zip(fields, keys), 1):
        original = inv["fields"][key]
        require(isinstance(field, dict) and set(field) ==
                {"name", "entity", "type", "size", "precision", "targets"}, "preview_keys")
        require(field["name"] == f"field{i}" and field["entity"] == aliases[original["object"]],
                "preview_name")
        kind, size, precision = field["type"], field["size"], field["precision"]
        require(type(size) is type(precision) is int and
                (kind, size, precision) == (original["semantic"], original["size"], original["precision"]),
                "preview_shape")
        require((kind == "text" and 1 <= size <= 254 and precision == 0)
                or (kind == "key" and size == 9 and precision == 0)
                or (kind == "flag" and size == 1 and precision == 0)
                or (kind == "reference" and size in (9, 13) and precision == 0)
                or (kind == "date" and size == 8 and precision == 0)
                or (kind == "number" and 1 <= size <= 20 and
                    (precision == 0 or 0 < precision < size - 1)), "preview_type")
        targets = field["targets"]
        require(original["targets"] == inv["dependencies"].get(key, [])
                and all(t in aliases for t in original["targets"])
                and targets == sorted(aliases[t] for t in original["targets"])
                and bool(targets) == (kind == "reference") and len(targets) == len(set(targets))
                and all(t in entities for t in targets), "preview_link")
    return True


def _status(ready=False, preview_ok=False):
    return dict(ready=ready, preview_allowed=preview_ok, exit_code=0 if ready else 2, **_FLAGS)


def _private_location(path):
    # Use the checkout root, not a substring match: this checkout may itself
    # be nested in someone else's .local, and docs/.local is packaged.
    module = Path(__file__).resolve()
    if module.parents[1].name == "src":
        checkout = module.parents[2]
        if path.is_relative_to(checkout):
            require(checkout / ".local" in path.parents, "distribution_path")
            return
    # Installed CLI invoked inside a source distribution or another checkout.
    for parent in path.parents:
        if (parent / "MANIFEST.in").is_file() or os.path.lexists(parent / ".git"):
            require(parent / ".local" in path.parents, "distribution_path")
            return


def _paths(source_id, sources, policy, output):
    require(isinstance(source_id, str) and re.fullmatch("[a-z][a-z0-9_-]{0,63}", source_id)
            and isinstance(sources, dict) and source_id in sources, "source_id")
    config = sources[source_id]
    require(isinstance(config, dict) and set(config) == {"root", "closed", "profile", "approved"}
            and config["closed"] is True and config["profile"] in PROFILES
            and isinstance(config["approved"], str)
            and re.fullmatch("[0-9a-f]{64}", config["approved"]), "source_config")
    root, rules, dest = map(local_path, (config["root"], policy, output))
    require(root != dest and root not in dest.parents and dest not in root.parents and
            rules.suffix.lower() == ".json" and root not in rules.parents and rules != root,
            "overlap")
    source_stamp = identity(checked(root, directory=True))
    checked(dest.parent, directory=True)
    checked(rules.parent, directory=True)
    for path in (root, rules, dest):
        _private_location(path)
    if os.path.lexists(rules):
        checked(rules)
    require(not os.path.lexists(dest), "output_exists")
    return config.copy(), root, rules, dest, source_stamp


def _write(dest, directory_id, name, raw):
    info = checked(dest, directory=True)
    require((info.st_dev, info.st_ino) == directory_id, "output_changed")
    with (dest / name).open("xb") as stream:
        stream.write(raw)


def _reason(error, default):
    return str(error) if isinstance(error, Blocked) else default


def build_plan(*, source_id, policy, output, sources=None, progress=None):
    """Write owner files into one new directory. Return only a minimal status."""
    try:
        if sources is None:
            sources = _json(os.environ["HARNESS77_DATA_SOURCES"])
        config, root, rules, dest, source_stamp = _paths(source_id, sources, policy, output)
        if progress:
            progress("checking_structure")
        candidate = None
        try:
            require(identity(checked(root, directory=True)) == source_stamp, "snapshot_changed")
            inv, recheck = inventory(root)
            try:
                raw = encode(preview(inv))
                require(validate_preview(raw, inv) is True, "preview_rejected")
                candidate = raw
            except Exception:
                candidate = None
            if progress:
                progress("checking_rules")
            try:
                before = identity(checked(rules))
                request = _json(small_file(rules, before, 8 * 1024**2).decode("utf-8-sig"))
                plan = evaluate(inv, request, config["profile"], config["approved"])
                require(identity(checked(rules)) == before, "policy_changed")
            except Exception as error:
                plan = refused(inv, _reason(error, "invalid_policy"))
            recheck()
        except Exception as error:
            reason = _reason(error, "source_unavailable")
            inv = {"blocked": reason}
            plan = dict(ready=False, conflicts=[reason], unclassified_fields=None)
            candidate = None
        status = _status(plan["ready"], candidate is not None)
        inv.update(format_version=_FORMAT, **_FLAGS)
        plan.update(format_version=_FORMAT, pending_checks=_CHECKS, **status)
        checked(dest.parent, directory=True)
        dest.mkdir(mode=0o700)
        info = checked(dest, directory=True)
        directory_id = info.st_dev, info.st_ino
        _write(dest, directory_id, "inventory.local.json", encode(inv))
        if candidate is not None:
            _write(dest, directory_id, "schema.preview.json", candidate)
        _write(dest, directory_id, "plan.local.json", encode(plan))
        return status
    except Exception:
        return _status()


class _Arguments(argparse.ArgumentParser):
    def error(self, message):
        raise Blocked("arguments")


def main(argv=None):
    try:
        parser = _Arguments(prog="harness77 data-plan", allow_abbrev=False)
        for option in ("--source-id", "--policy", "--output"):
            parser.add_argument(option, required=True, action="append")
        options = vars(parser.parse_args(argv))
        require(all(len(values) == 1 for values in options.values()), "arguments")
        status = build_plan(**{k: v[0] for k, v in options.items()})
    except Exception:
        status = _status()
    print(json.dumps(status, sort_keys=True))
    return status["exit_code"]
