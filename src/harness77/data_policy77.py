"""Closed declarative rules for planning only. Never evaluate a value or expression."""
from collections import defaultdict, deque
from datetime import date
from graphlib import CycleError, TopologicalSorter
import re

from .data_inventory77 import Blocked, encode, fingerprint, require


PROFILES = ("model", "local")
_KEYS = {"schema", "version", "profile", "roots", "exclude", "budget", "period",
         "opening", "dates", "rules", "return"}
_OPERATIONS = {
    "text": {"clear", "synthetic"}, "key": {"new_key"}, "flag": {"synthetic"},
    "reference": {"map"}, "date": {"generate", "keep"}, "number": {"generate", "sum", "keep"},
    "container": {"dispatch"}, "empty": {"clear"},
}


def _canonical(value):
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items()}
    if isinstance(value, list):
        return sorted((_canonical(v) for v in value), key=encode)
    return value


def policy_digest(policy):
    """Every list in this format is an unordered collection, including sum inputs."""
    return fingerprint(_canonical(policy))


def _day(value):
    require(isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value), "invalid_date")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise Blocked("invalid_date") from None


def _subset(items, choices):
    require(isinstance(items, list) and all(isinstance(i, str) and i in choices for i in items)
            and len(set(items)) == len(items), "invalid_selection")
    return set(items)


def _capacity(field):
    """Inclusive bounds in scaled integer units, reserving space for sign and decimal point."""
    precision = field["precision"]
    digits = field["size"] - bool(precision)
    low = 1 - 10 ** (digits - 1) if digits - 1 > precision else 0
    return low, 10 ** digits - 1


def _rule(key, field, rule, fields, profile, excluded):
    op = rule.get("op")
    semantic = field["semantic"]
    require(isinstance(op, str), "invalid_operation")
    if excluded:
        require(op == "exclude" and set(rule) == {"field", "op"}, "excluded_field")
        return
    require(op in _OPERATIONS[semantic], "incompatible_operation")
    keys = {"field", "op"}
    if op == "keep":
        require(profile == "local", "exact_forbidden")
    elif op == "map":
        keys.update(("targets", "empty"))
        # Empty references may stay empty. Every nonempty variant needs a target.
        require(rule.get("empty") in ("preserve", "required") and
                _subset(rule.get("targets"), field["targets"]) == set(field["targets"]), "reference")
        require(not field.get("required") or rule["empty"] == "required", "required_link")
    elif op == "generate":
        keys.update(("min", "max"))
        low, high = rule.get("min"), rule.get("max")
        if semantic == "date":
            require(_day(low) < _day(high), "date_range")
        else:
            # Integer units of the least significant decimal place.
            minimum, maximum = _capacity(field)
            require(type(low) is type(high) is int and minimum <= low < high <= maximum,
                    "numeric_range")
    elif op == "sum":
        keys.add("inputs")
        inputs = _subset(rule.get("inputs"), fields)
        require(len(inputs) >= 2 and key not in inputs and all(
            fields[i]["semantic"] == "number" and fields[i]["precision"] == field["precision"]
            and i.partition(".")[0] == key.partition(".")[0]
            and fields[i]["object"] == field["object"] for i in inputs), "calculation")
    require(set(rule) == keys, "unexpected_parameter")


def _check_calculations(fields, decisions, conflicts):
    """Propagate entire approved ranges through sums, without evaluating any records."""
    calculations = {key: d["parameters"]["inputs"] for key, d in decisions.items() if d["op"] == "sum"}
    ranges = {}

    def block(key, reason):
        conflicts.add(reason)
        decisions[key] = _decision(decisions[key]["version"], "block", reason)

    order = TopologicalSorter(calculations)
    try:
        order.prepare()
    except CycleError:
        # Acyclic branches are still available via get_ready().
        conflicts.add("calculation_cycle")
    while order.is_active():
        ready = order.get_ready()
        for key in ready:
            decision = decisions[key]
            if decision["op"] == "generate":
                params = decision["parameters"]
                ranges[key] = params["min"], params["max"]
            elif decision["op"] == "keep":
                ranges[key] = _capacity(fields[key])
            elif decision["op"] == "sum":
                inputs = calculations.pop(key)
                if not all(i in ranges for i in inputs):
                    block(key, "calculation_input")
                    continue
                low = sum(ranges[i][0] for i in inputs)
                high = sum(ranges[i][1] for i in inputs)
                minimum, maximum = _capacity(fields[key])
                if low < minimum or high > maximum:
                    block(key, "calculation_range")
                else:
                    ranges[key] = low, high
        order.done(*ready)
    for key in calculations:
        block(key, "calculation_cycle")


def _graph(inv, policy, roots, excluded, conflicts):
    objects, fields = inv["objects"], inv["fields"]
    budget = policy["budget"]
    require(type(budget) is int and 1 <= budget <= 10000, "invalid_budget")
    period = policy["period"]
    require(isinstance(period, dict) and set(period) == {"from_inclusive", "to_exclusive"}, "period")
    start, end = _day(period["from_inclusive"]), _day(period["to_exclusive"])
    require(start < end, "period")
    opening = _subset(policy["opening"], objects)
    dates = policy["dates"]
    require(isinstance(dates, dict) and dates.keys() <= inv["dependencies"].keys(), "dependency_date")
    edges = defaultdict(set)
    needed = set()
    for key, field in fields.items():
        owner = field["object"]
        if field["column"] == "1SCONST.VALUE" and owner != "1SCONST":
            edges[owner].add("1SCONST")
        if field["role"] == "periodic" and owner not in excluded:
            needed.add(owner)
        edges[owner].update(field["targets"])
        if key in dates:
            require(owner not in excluded and field.get("code") == "O", "dependency_date")
            if not start <= _day(dates[key]) < end:
                needed.update(field["targets"])
    for key, obj in objects.items():
        if obj.get("exclude_only") and key not in excluded:
            conflicts.add("exclusion_required")
        if obj.get("mode") == "balance" and key not in excluded:
            needed.add(key)
    scenario = policy["return"]
    if scenario is not None:
        require(isinstance(scenario, dict) and set(scenario) ==
                {"document", "basis", "item", "unit", "warehouse", "register"}, "return_roles")
        document, register = scenario["document"], scenario["register"]
        require(document in roots and objects[document]["code"] == "O"
                and register in objects and objects[register].get("mode") == "balance", "return_scope")
        edges[document].add(register)
        used = set()
        targets = set()
        for role in ("basis", "item", "unit", "warehouse"):
            key = scenario[role]
            require(key in fields and key not in used and fields[key]["object"] == document and
                    fields[key].get("code") == ("O" if role == "basis" else "B"), "return_link")
            used.add(key)
            require(len(fields[key]["targets"]) == 1 and document not in fields[key]["targets"], "return_target")
            targets.update(fields[key]["targets"])
        require(len(targets) == 4, "return_target")
        require(scenario["basis"] in dates, "basis_date")
    if not roots or roots & excluded or "1SUSERS" not in excluded:
        conflicts.add("scope")
    queue = deque(sorted(roots))
    visited = set()
    while queue:
        node = queue.popleft()
        if node in excluded:
            conflicts.add("excluded_target")
        elif node not in visited:
            if len(visited) >= budget:
                conflicts.add("budget_exhausted")
                break
            visited.add(node)
            queue.extend(sorted(edges[node] - visited))
    if visited | excluded != objects.keys():
        conflicts.add("unclassified_object")
    if needed - opening:
        conflicts.add("opening_required")
    if opening - needed:
        conflicts.add("unexpected_opening")
    return dict(visited=sorted(visited), required_opening=sorted(needed),
                dependencies={k: sorted(v) for k, v in edges.items() if v})


def _decision(version, op, reason, **extra):
    return dict(version=version, op=op, reason=reason, **extra)


def refused(inv, reason):
    """Known structure, unusable policy. No decision may inherit an older rule."""
    decisions = {group: {k: _decision("guard-1", "block", reason) for k in inv[group]}
                 for group in ("files", "objects", "tables", "fields")}
    return dict(ready=False, schema=inv["schema"], conflicts=[reason], decisions=decisions,
                unclassified_fields=len(inv["fields"]))


def evaluate(inv, policy, profile, approved):
    """All exclusions and implicit system decisions are bound to the same version."""
    require(isinstance(policy, dict) and set(policy) == _KEYS, "policy_keys")
    policy = _canonical(policy)
    version = policy["version"]
    require(type(version) is int and 1 <= version < 2**31 and policy["profile"] in PROFILES, "policy_version")
    digest = fingerprint(policy)
    conflicts = set()
    if approved != digest:
        conflicts.add("unapproved_policy")
    if policy["profile"] != profile:
        conflicts.add("destination_changed")
    if policy["schema"] != inv["schema"]:
        conflicts.add("schema_changed")
    roots = _subset(policy["roots"], inv["objects"])
    excluded = _subset(policy["exclude"], inv["objects"])
    graph = _graph(inv, policy, roots, excluded, conflicts)
    groups = defaultdict(list)
    fields = inv["fields"]
    require(isinstance(policy["rules"], list), "rules")
    for rule in policy["rules"]:
        require(isinstance(rule, dict) and isinstance(rule.get("field"), str), "rule")
        if rule["field"] not in fields:
            conflicts.add("unknown_field")
        else:
            groups[rule["field"]].append(rule)

    def scope(owner):
        if owner in excluded:
            return _decision(version, "exclude", "owner_exclusion")
        if inv["objects"][owner].get("exclude_only"):
            return _decision(version, "block", "exclusion_required")
        if owner in graph["visited"]:
            return _decision(version, "include", "root" if owner in roots else "dependency")
        return _decision(version, "block", "outside_scope")

    decisions = {"objects": {key: scope(key) for key in inv["objects"]},
                 "tables": {key: scope(t["object"]) for key, t in inv["tables"].items()},
                 "files": {}, "fields": {}}
    for name in inv["files"]:
        if name in inv["skipped"]:
            decision = _decision(version, "exclude", inv["skipped"][name])
        elif name.endswith(".DBF"):
            decision = scope(inv["tables"][name[:-4]]["object"])
        else:
            decision = _decision(version, "structure", "metadata")
        decisions["files"][name] = decision
    for key, field in fields.items():
        try:
            choices = groups[key]
            require(choices, "missing_rule")
            require(len(choices) == 1, "conflicting_rules")
            rule = choices[0]
            excluded_field = field["object"] in excluded
            _rule(key, field, rule, fields, profile, excluded_field)
            if not excluded_field:
                require(not excluded.intersection(field["targets"]), "excluded_target")
                if policy["return"] and key in policy["return"].values():
                    require(rule.get("empty") == "required", "required_link")
            decision = _decision(version, rule["op"], "owner_exclusion" if excluded_field else field["role"],
                                 parameters={k: v for k, v in rule.items() if k not in ("op", "field")})
        except Blocked as error:
            conflicts.add(str(error))
            decision = _decision(version, "block", str(error))
        decisions["fields"][key] = decision
    _check_calculations(fields, decisions["fields"], conflicts)
    unclassified = sum(d["op"] == "block" for d in decisions["fields"].values())
    return dict(policy_version=version, policy_digest=digest, profile=profile,
                policy_profile=policy["profile"], schema=inv["schema"],
                period=policy["period"], dates=policy["dates"], opening=policy["opening"],
                roots=policy["roots"], budget=policy["budget"], scenario=policy["return"],
                graph=graph, decisions=decisions, exclusions=sorted(excluded), conflicts=sorted(conflicts),
                unclassified_fields=unclassified, ready=not conflicts and unclassified == 0)
