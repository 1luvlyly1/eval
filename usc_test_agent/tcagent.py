from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal, getcontext
from functools import lru_cache
import ast
import difflib
import hashlib
import itertools
import json
import re
import textwrap

import yaml

# ---- dsl

getcontext().prec = 40

FUNCS = {"MIN", "MAX", "IS_NULL", "COALESCE", "IN", "NOT_IN", "ABS"}
_ALLOWED = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.Call,
    ast.Name, ast.Load, ast.Constant, ast.List, ast.Tuple,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.USub, ast.UAdd, ast.Not, ast.And, ast.Or,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
)

class DSLError(ValueError):
    pass

def to_value(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, Decimal):
        return v
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, float):
        return Decimal(repr(v))
    if isinstance(v, str):
        s = v.strip()
        if s == "" or s.upper() in ("NULL", "NONE", "NAN"):
            return None
        try:
            return Decimal(s)
        except Exception:
            return v
    return v

@lru_cache(maxsize=4096)
def parse(expr: str) -> ast.Expression:
    try:
        tree = ast.parse(str(expr).strip(), mode="eval")
    except SyntaxError as e:
        raise DSLError(f"syntax error in {expr!r}: {e.msg}") from None
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED):
            raise DSLError(f"not allowed in {expr!r}: {type(node).__name__}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in FUNCS:
                raise DSLError(f"unknown function in {expr!r}")
            if node.keywords:
                raise DSLError(f"keyword args not allowed in {expr!r}")
    return tree

def names(expr: str) -> set[str]:
    out = set()
    for node in ast.walk(parse(expr)):
        if isinstance(node, ast.Name) and node.id not in FUNCS and node.id != "NULL":
            out.add(node.id)
    return out

class _Eval:
    def __init__(self, env: dict, log: dict | None, tag: str):
        self.env, self.log, self.tag = env, log, tag

    def ev(self, n):
        m = getattr(self, "_" + type(n).__name__, None)
        if m is None:
            raise DSLError(f"cannot evaluate {type(n).__name__}")
        return m(n)

    def _Expression(self, n):
        return self.ev(n.body)

    def _Constant(self, n):
        if isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
            return Decimal(repr(n.value)) if isinstance(n.value, float) else Decimal(n.value)
        return n.value

    def _Name(self, n):
        if n.id == "NULL":
            return None
        if n.id not in self.env:
            raise DSLError(f"unknown variable {n.id!r}")
        return self.env[n.id]

    def _List(self, n):
        return [self.ev(e) for e in n.elts]

    _Tuple = _List

    def _UnaryOp(self, n):
        v = self.ev(n.operand)
        if isinstance(n.op, ast.Not):
            return not bool(v)
        if v is None:
            return None
        return -v if isinstance(n.op, ast.USub) else v

    def _BinOp(self, n):
        a, b = self.ev(n.left), self.ev(n.right)
        if a is None or b is None:
            return None
        if isinstance(n.op, ast.Add):
            return a + b
        if isinstance(n.op, ast.Sub):
            return a - b
        if isinstance(n.op, ast.Mult):
            return a * b
        if b == 0:
            raise DSLError("division by zero")
        return a / b

    def _BoolOp(self, n):
        if isinstance(n.op, ast.And):
            return all(bool(self.ev(v)) for v in n.values)
        return any(bool(self.ev(v)) for v in n.values)

    def _Compare(self, n):
        left = self.ev(n.left)
        for op, comp in zip(n.ops, n.comparators):
            right = self.ev(comp)
            if left is None or right is None:
                return False
            if isinstance(left, str) != isinstance(right, str):
                ok = isinstance(op, ast.NotEq)
            else:
                ok = {ast.Eq: left == right, ast.NotEq: left != right,
                      ast.Lt: left < right if not isinstance(left, str) else False,
                      ast.LtE: left <= right if not isinstance(left, str) else False,
                      ast.Gt: left > right if not isinstance(left, str) else False,
                      ast.GtE: left >= right if not isinstance(left, str) else False}[type(op)]
            if not ok:
                return False
            left = right
        return True

    def _Call(self, n):
        f = n.func.id
        if f in ("IN", "NOT_IN"):
            v, lst = self.ev(n.args[0]), self.ev(n.args[1])
            if v is None:
                return False
            return (v in lst) if f == "IN" else (v not in lst)
        args = [self.ev(a) for a in n.args]
        if f == "IS_NULL":
            return args[0] is None
        if f == "COALESCE":
            return next((a for a in args if a is not None), None)
        if f == "ABS":
            return None if args[0] is None else abs(args[0])
        vals = [(i, a) for i, a in enumerate(args) if a is not None]
        if not vals:
            res = None
            winners = []
        else:
            res = (min if f == "MIN" else max)(a for _, a in vals)
            winners = [i for i, a in vals if a == res]
        if self.log is not None:
            self.log[f"{self.tag}:{f}@{n.col_offset}"] = {
                "fn": f, "winners": winners, "values": [None if a is None else str(a) for a in args]}
        return res

def evaluate(expr: str, env: dict, log: dict | None = None, tag: str = ""):
    return _Eval(env, log, tag).ev(parse(expr))

def minmax_calls(expr: str):
    tree = parse(expr)
    out = []

    def walk(node, parent=None):
        if isinstance(node, ast.Call) and node.func.id in ("MIN", "MAX"):
            key = f"{node.func.id}@{node.col_offset}"
            out.append((key, node.func.id, len(node.args), parent[0] if parent else None,
                        parent[1] if parent else None))
            for i, a in enumerate(node.args):
                walk(a, (key, i))
            return
        for ch in ast.iter_child_nodes(node):
            walk(ch, parent)

    walk(tree.body)
    return out

def comparisons(expr: str):
    out = []
    for node in ast.walk(parse(expr)):
        if isinstance(node, ast.Compare):
            seq = [node.left] + list(node.comparators)
            for a, b in zip(seq, seq[1:]):
                for x, y in ((a, b), (b, a)):
                    if isinstance(x, ast.Name) and isinstance(y, ast.Constant) \
                            and isinstance(y.value, (int, float)) and not isinstance(y.value, bool):
                        out.append((x.id, Decimal(repr(y.value)) if isinstance(y.value, float) else Decimal(y.value)))
    return out

def conjuncts(expr: str) -> list[str]:
    tree = parse(expr)
    body = tree.body
    if isinstance(body, ast.BoolOp) and isinstance(body.op, ast.And):
        return [ast.unparse(v) for v in body.values]
    return [ast.unparse(body)]

def string_literals(expr: str) -> set[str]:
    return {n.value for n in ast.walk(parse(expr)) if isinstance(n, ast.Constant) and isinstance(n.value, str)}


# ---- oracle

def topo_order(specs: list[dict]) -> list[dict]:
    by_out = {s["output"]: s for s in specs}
    seen, order = set(), []

    def visit(s, stack=()):
        if s["rule_id"] in seen:
            return
        if s["rule_id"] in stack:
            raise ValueError(f"cycle at {s['rule_id']}")
        for inp in s["inputs"]:
            if inp in by_out:
                visit(by_out[inp], stack + (s["rule_id"],))
        seen.add(s["rule_id"])
        order.append(s)

    for s in specs:
        visit(s)
    return order

def leaf_inputs(specs: list[dict]) -> dict[str, dict]:
    outs = {s["output"] for s in specs}
    leaves = {}
    for s in specs:
        for name, meta in s["inputs"].items():
            if name not in outs:
                leaves.setdefault(name, dict(meta))
    return leaves

def _effective_inputs(spec, env, assumptions):
    eff = {}
    for name, meta in spec["inputs"].items():
        v = to_value(env.get(name))
        policy = meta.get("null", "KEEP")
        if v is None:
            if policy == "UNSPECIFIED":
                assumptions.append(f"{spec['rule_id']}: {name}=NULL behaviour not specified, assumed {meta.get('assume', 'KEEP')}")
                policy = meta.get("assume", "KEEP")
            if policy == "ZERO":
                v = Decimal(0)
        eff[name] = v
    return eff

def run_rule(spec: dict, env: dict) -> dict:
    assumptions: list[str] = []
    log: dict = {}
    rid = spec["rule_id"]
    eff = _effective_inputs(spec, env, assumptions)
    local = dict(eff)
    lets = {}
    for var, expr in spec.get("let", []):
        local[var] = lets[var] = evaluate(expr, local, log, rid)
    path, matched, result = None, None, None
    for i, o in enumerate(spec.get("overrides", [])):
        if evaluate(o["when"], local, None, rid):
            path, matched, result = "override", i, evaluate(o["then"], local, log, rid)
            break
    if path is None:
        if spec.get("table"):
            for i, row in enumerate(spec["table"]):
                if evaluate(row["when"], local, None, rid):
                    path, matched, result = "table", i, evaluate(row["then"], local, log, rid)
                    break
            if path is None:
                path = "default"
                d = spec.get("default")
                result = None if d is None else evaluate(d, local, log, rid)
                if d is None:
                    assumptions.append(f"{rid}: no table row matched and no default (gap)")
        else:
            path, result = "formula", evaluate(spec["result"], local, log, rid)
    raw = result
    post_fired = []
    for i, step in enumerate(spec.get("post", [])):
        if "round" in step:
            if result is not None:
                unit = Decimal(str(step["unit"]))
                rounded = (result / unit).to_integral_value(rounding=ROUND_FLOOR) * unit
                if rounded != result:
                    post_fired.append(i)
                result = rounded
        else:
            if evaluate(step["when"], {**local, "result": result}, None, rid):
                result = evaluate(step["then"], {**local, "result": result}, log, rid)
                post_fired.append(i)
    return {"rule_id": rid, "output": spec["output"], "inputs": eff, "lets": lets, "path": path,
            "matched": matched, "raw": raw, "post_fired": post_fired, "result": result,
            "minmax": log, "assumptions": assumptions}

def run_all(specs: list[dict], features: dict) -> dict:
    env = {k: to_value(v) for k, v in features.items()}
    trace = {}
    for spec in topo_order(specs):
        t = run_rule(spec, env)
        trace[spec["rule_id"]] = t
        env[spec["output"]] = t["result"]
    return trace

def tvar(trace: dict, ref: str):
    rid, var = ref.split(".", 1)
    t = trace[rid]
    if var in ("raw", "result"):
        return t[var]
    if var in t["lets"]:
        return t["lets"][var]
    return t["inputs"].get(var)

def rows_matching(spec: dict, local: dict) -> dict:
    hit = {"override": [], "table": []}
    for kind in ("override", "table"):
        key = "overrides" if kind == "override" else "table"
        for i, r in enumerate(spec.get(key, [])):
            if evaluate(r["when"], local):
                hit[kind].append((i, evaluate(r["then"], local)))
    return hit


# ---- analysis

def _dp(d: Decimal) -> int:
    return max(0, -d.normalize().as_tuple().exponent)

def epsilon_for(lits: list[Decimal]) -> Decimal:
    dp = max((_dp(l) for l in lits), default=0)
    return Decimal(1) if dp == 0 else Decimal(1).scaleb(-(dp + 1))

def ancestors(specs: list[dict]) -> dict[str, set[str]]:
    by_out = {s["output"]: s for s in specs}
    memo: dict[str, set[str]] = {}

    def leaves(s):
        if s["rule_id"] in memo:
            return memo[s["rule_id"]]
        acc = set()
        for i in s["inputs"]:
            acc |= leaves(by_out[i]) if i in by_out else {i}
        memo[s["rule_id"]] = acc
        return acc

    for s in specs:
        leaves(s)
    return memo

def _conditions(spec):
    for k in ("overrides", "table"):
        for i, r in enumerate(spec.get(k, [])):
            yield k, i, r["when"]
    for i, st in enumerate(spec.get("post", [])):
        if "when" in st:
            yield "post", i, st["when"]

def _thresholds(spec) -> dict[str, list[Decimal]]:
    out: dict[str, list[Decimal]] = {}
    for _, _, cond in _conditions(spec):
        for var, lit in comparisons(cond):
            out.setdefault(var, []).append(lit)
    return out

def _local(trace_rule: dict) -> dict:
    return {**trace_rule["inputs"], **trace_rule["lets"]}

def static_issues(specs: list[dict], feature_names: dict[str, str] | None = None) -> list[dict]:
    issues = []

    def add(sev, kind, rule, text, question=""):
        issues.append({"id": f"ISS{len(issues)+1:03d}", "severity": sev, "type": kind, "rule_id": rule,
                       "text": text, "question": question})

    if feature_names is not None:
        lower = {n.lower(): n for n in feature_names}
        for leaf, meta in leaf_inputs(specs).items():
            if leaf.lower() not in lower:
                users = [s["rule_id"] for s in specs if leaf in s["inputs"]]
                cands = difflib.get_close_matches(leaf.lower(), list(lower), n=5, cutoff=0.5)
                add("BLOCKER", "EXTERNAL_INPUT", ",".join(users),
                    f"Input '{leaf}' is not in the feature dictionary or XML template; it cannot be filled directly.",
                    f"Is '{leaf}' produced by an upstream rule set (which one?) or does it map to a feature? "
                    f"Name-based candidates: {', '.join(lower[c] for c in cands) or 'none'}")

    for spec in specs:
        rid = spec["rule_id"]
        for name, meta in spec["inputs"].items():
            if meta.get("null") == "UNSPECIFIED":
                add("MAJOR", "NULL_UNSPECIFIED", rid,
                    f"Behaviour when '{name}' is NULL is not specified (oracle assumes {meta.get('assume', 'KEEP')}).",
                    f"If {name} is NULL, is it treated as 0, or is the result NULL / an error?")
        if spec.get("table") or spec.get("overrides"):
            ths = _thresholds(spec)
            axes = {}
            for var, lits in ths.items():
                if var == "result":
                    continue
                eps = epsilon_for(lits)
                pts = sorted({p for l in lits for p in (l - eps, l, l + eps)})
                if spec["inputs"].get(var, {}).get("null") in ("KEEP", "UNSPECIFIED"):
                    pts.append(None)
                axes[var] = pts
            for name, meta in spec["inputs"].items():
                if meta.get("kind") == "category":
                    axes[name] = list(meta.get("values", [])) + ["__OTHER__", None]
            keys = list(axes)
            seen, conflict_issue = set(), {}
            for combo in itertools.product(*[axes[k] for k in keys]):
                local = {n: (None if meta.get("null") == "KEEP" else Decimal(0)) for n, meta in spec["inputs"].items()}
                for var, _ in spec.get("let", []):
                    local[var] = Decimal(0)
                local.update(dict(zip(keys, combo)))
                try:
                    hit = rows_matching(spec, local)
                except DSLError:
                    continue
                pt = ", ".join(f"{k}={'NULL' if v is None else v}" for k, v in zip(keys, combo))
                tvals = {str(v) for _, v in hit["table"]}
                if len(tvals) > 1:
                    sig = ("OVERLAP", tuple(i for i, _ in hit["table"]))
                    if sig not in seen:
                        seen.add(sig)
                        add("BLOCKER", "OVERLAP", rid, f"Several table rows match at [{pt}] with different outputs: "
                            + "; ".join(f"row {i+1} -> {v}" for i, v in hit["table"]),
                            "Which row should apply?")
                if hit["override"] and hit["table"]:
                    ov = hit["override"][0][1]
                    if any(v != ov for _, v in hit["table"]):
                        sig = ("CONFLICT", hit["override"][0][0])
                        if sig in seen:
                            conflict_issue[sig]["text"] += f"; [{pt}] rows " + ", ".join(
                                f"{i+1} -> {v}" for i, v in hit["table"])
                        else:
                            seen.add(sig)
                            src = spec["overrides"][hit["override"][0][0]].get("src", "special rule")
                            add("BLOCKER", "CONFLICT", rid,
                                f"At [{pt}] the special rule ({src}) returns {ov} but the table row(s) "
                                + ", ".join(f"{i+1}" for i, _ in hit["table"]) + " return "
                                + ", ".join(str(v) for _, v in hit["table"]),
                                "Which one wins? Today the special rule makes those table rows unreachable.")
                            conflict_issue[sig] = issues[-1]
                if spec.get("table") and not hit["table"] and not hit["override"] and spec.get("default") is None:
                    sig = ("GAP", pt.split(",")[0])
                    if sig not in seen:
                        seen.add(sig)
                        add("MAJOR", "GAP", rid, f"No row matches at [{pt}] and there is no default.",
                            "What should the output be here?")
        for n in spec.get("notes", []):
            add(n.get("severity", "MINOR"), n.get("type", "NOTE"), rid, n["text"], n.get("question", ""))
    return issues

def make_goals(specs: list[dict]) -> list[dict]:
    goals = []
    leaves_meta = leaf_inputs(specs)
    anc = ancestors(specs)
    outs = {s["output"] for s in specs}

    def add(rule, kind, desc, check, target=None, leaves=None):
        goals.append({"id": f"G{len(goals)+1:03d}", "rule_id": rule, "kind": kind, "desc": desc,
                      "check": check, "target": target, "leaves": sorted(leaves or anc[rule])})

    for spec in topo_order(specs):
        rid = spec["rule_id"]
        short = rid.split("_")[-1]
        for i, o in enumerate(spec.get("overrides", [])):
            add(rid, "BRANCH", f"{short}: special rule fires [{o['when']}] -> {o['then']}",
                lambda tr, f, rid=rid, i=i: tr[rid]["path"] == "override" and tr[rid]["matched"] == i)
        for i, r in enumerate(spec.get("table", [])):
            add(rid, "BRANCH", f"{short}: table row {i+1} [{r['when']}] -> {r['then']}",
                lambda tr, f, rid=rid, i=i: tr[rid]["path"] == "table" and tr[rid]["matched"] == i)
        ths = _thresholds(spec)
        eps = {v: epsilon_for(l) for v, l in ths.items()}
        seen = set()
        for where, i, cond in _conditions(spec):
            parts = conjuncts(cond)
            for part in parts:
                for var, lit in comparisons(part):
                    ref = f"{rid}.raw" if var == "result" else f"{rid}.{var}"
                    ctx = tuple(p for p in parts if var not in names(p))
                    for val in (lit - eps[var], lit, lit + eps[var]):
                        key = (ref, val, ctx)
                        if key in seen:
                            continue
                        seen.add(key)
                        ctxs = f" | {' and '.join(ctx)}" if ctx else ""
                        add(rid, "BOUNDARY", f"{short}: {ref.split('.',1)[1]} = {val}{ctxs}",
                            lambda tr, f, rid=rid, ref=ref, val=val, ctx=ctx:
                                tvar(tr, ref) == val and all(evaluate(c, _local(tr[rid])) for c in ctx),
                            target=(ref, val))
        for i, st in enumerate(spec.get("post", [])):
            if "round" in st:
                u = Decimal(str(st["unit"]))
                add(rid, "ROUND", f"{short}: value has a remainder below {u} -> rounded down",
                    lambda tr, f, rid=rid, i=i, u=u: i in tr[rid]["post_fired"] and tr[rid]["raw"] is not None and tr[rid]["raw"] >= u)
                add(rid, "ROUND", f"{short}: value is an exact multiple of {u} (no rounding)",
                    lambda tr, f, rid=rid, u=u: tr[rid]["raw"] is not None and tr[rid]["raw"] > 0 and tr[rid]["raw"] % u == 0)
            else:
                add(rid, "POST", f"{short}: post rule fires [{st['when']}] -> {st['then']}",
                    lambda tr, f, rid=rid, i=i: i in tr[rid]["post_fired"])
        if spec.get("result"):
            calls = minmax_calls(spec["result"])
            args_src = _call_args(spec["result"])
            for key, fn, n, parent, pidx in calls:
                for k in range(n):
                    def chk(tr, f, rid=rid, key=key, k=k, parent=parent, pidx=pidx):
                        mm = tr[rid]["minmax"]
                        me = mm.get(f"{rid}:{key}")
                        if not me or me["winners"] != [k]:
                            return False
                        if parent:
                            pm = mm.get(f"{rid}:{parent}")
                            return bool(pm) and pm["winners"] == [pidx]
                        return True
                    nested = f" (and {parent.split('@')[0]} picks this branch)" if parent else ""
                    add(rid, "BINDING", f"{short}: {fn} picks '{args_src[key][k]}'{nested}", chk)
        zero_leaves = [n for n, m in spec["inputs"].items() if n not in outs and m.get("null") in ("ZERO", "UNSPECIFIED", "KEEP")
                       and m.get("kind") != "category"]
        for n in zero_leaves:
            add(rid, "NULL", f"{short}: {n} is NULL",
                lambda tr, f, n=n: to_value(f.get(n)) is None, leaves=[n])
        zl = [n for n, m in spec["inputs"].items() if n not in outs and m.get("null") == "ZERO"]
        if len(zl) >= 2:
            add(rid, "NULL", f"{short}: all of {', '.join(zl)} are NULL",
                lambda tr, f, zl=tuple(zl): all(to_value(f.get(n)) is None for n in zl), leaves=zl)
        hints = spec.get("test_hints", {})
        for n in hints.get("negative_inputs", []):
            pos_ref = f"{rid}.{spec['let'][0][0]}" if spec.get("let") else f"{rid}.raw"
            add(rid, "NEGATIVE", f"{short}: {n} < 0 while the total stays > 0 (computed as-is, sign unchanged)",
                lambda tr, f, n=n, ref=pos_ref: (to_value(f.get(n)) or 0) < 0 and (tvar(tr, ref) or 0) > 0, leaves=[n])
        for n in hints.get("ignored_inputs", []):
            add(rid, "IGNORED", f"{short}: {n} is large but must not change the result",
                lambda tr, f, n=n, rid=rid: (to_value(f.get(n)) or 0) >= 10**9 and (tr[rid]["raw"] or 0) > 0, leaves=[n])
        for n, m in spec["inputs"].items():
            if m.get("kind") == "category" and n in leaves_meta:
                vals = list(m.get("values", []))
                probes = vals + ["__OTHER__", None] + ([vals[0].lower()] if vals and vals[0].lower() != vals[0] else [])
                for v in probes:
                    label = "NULL" if v is None else ("another value" if v == "__OTHER__" else repr(v))
                    pend = (v is not None and v != "__OTHER__" and v not in vals)
                    add(rid, "CATEGORY", f"{short}: {n} = {label}" + (" (case differs from the rule)" if pend else ""),
                        lambda tr, f, n=n, v=v, vals=tuple(vals):
                            (to_value(f.get(n)) is None) if v is None else
                            ((f.get(n) not in vals and f.get(n) is not None and f.get(n).upper() not in vals) if v == "__OTHER__" else f.get(n) == v),
                        leaves=[n])
                    if pend:
                        goals[-1]["pending"] = f"{n}: case-insensitive matching not specified"
    return goals

def _call_args(expr: str) -> dict:
    import ast
    tree = parse(expr)
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.func.id in ("MIN", "MAX"):
            out[f"{node.func.id}@{node.col_offset}"] = [ast.unparse(a) for a in node.args]
    return out


# ---- search

D = Decimal
LADDER = {
    "amount": [D(x) for x in ("-1000000000", "-1000", "-1", "0", "1", "1000000", "10000000", "50000000",
                               "100000000", "300000000", "500000000", "1000000000", "5000000000",
                               "10000000000", "20000000000", "50000000000", "100000000000", "200000000000")],
    "ratio": [D(x) for x in ("-0.1", "-0.001", "0", "0.00001", "0.0001", "0.001", "0.0028", "0.005", "0.0135",
                              "0.03", "0.0427", "0.05", "0.1", "0.5", "1")],
}
QUANT = {"amount": D("0.01"), "ratio": D("0.00000001")}

def _domain(meta, kind_default="amount"):
    if meta.get("kind") == "category":
        return list(meta.get("values", [])) + ["OTHER_PROGRAM", None, (meta.get("values") or ["x"])[0].lower()]
    return LADDER.get(meta.get("kind", kind_default), LADDER["amount"]) + [None]

def _q(x: D, kind: str) -> D:
    q = QUANT.get(kind, QUANT["amount"])
    if x == x.to_integral_value():
        return x.quantize(D(1))
    return x.quantize(q)

class Searcher:
    def __init__(self, specs, seeds: list[dict], budget: int = 20000):
        self.specs = specs
        self.leaves = leaf_inputs(specs)
        self.seeds = seeds
        self.evals = 0
        self.budget = budget

    def run(self, feats):
        self.evals += 1
        return run_all(self.specs, feats)

    def ok(self, goal, feats):
        try:
            tr = self.run(feats)
            return goal["check"](tr, feats), tr
        except DSLError:
            return False, None

    def solve(self, goal, base, leaf):
        ref, val = goal["target"]
        kind = self.leaves[leaf].get("kind", "amount")
        if kind == "category":
            return None

        def f(x):
            feats = dict(base)
            feats[leaf] = x
            try:
                v = tvar(self.run(feats), ref)
            except DSLError:
                return None
            return None if v is None else v - val

        pts = sorted(set(LADDER[kind] + [val, -val, val * 10, val * 20, val / D("0.05") if kind == "amount" else val]))
        vals = [(x, f(x)) for x in pts]
        vals = [(x, y) for x, y in vals if y is not None]
        for x, y in vals:
            if y == 0:
                feats = dict(base); feats[leaf] = x
                if self.ok(goal, feats)[0]:
                    return feats
        for (a, fa), (b, fb) in zip(vals, vals[1:]):
            if (fa < 0) == (fb < 0):
                continue
            for _ in range(80):
                if fb == fa:
                    break
                x = _q(a + (-fa) * (b - a) / (fb - fa), kind)
                if not (min(a, b) <= x <= max(a, b)) or x in (a, b):
                    x = _q((a + b) / 2, kind)
                    if x in (a, b):
                        break
                fx = f(x)
                if fx is None:
                    break
                if fx == 0:
                    feats = dict(base); feats[leaf] = x
                    if self.ok(goal, feats)[0]:
                        return feats
                    break
                if (fx < 0) == (fa < 0):
                    a, fa = x, fx
                else:
                    b, fb = x, fx
        return None

    def find(self, goal):
        all_seeds = self.seeds
        clean = [s for s in all_seeds if not any(t["assumptions"] for t in self.run(s["values"]).values())]
        for seeds in ([clean, all_seeds] if len(clean) < len(all_seeds) else [all_seeds]):
            self.seeds = seeds
            try:
                r = self._find(goal)
            finally:
                self.seeds = all_seeds
            if r is not None and (seeds is all_seeds or not any(
                    t["assumptions"] for t in self.run(r[1]).values()) or goal["kind"] in ("NULL",)):
                return r
        return None

    def _find(self, goal):
        cands = [l for l in goal["leaves"] if l in self.leaves] or list(self.leaves)
        for s in self.seeds:
            if self.ok(goal, s["values"])[0]:
                return s, dict(s["values"]), "seed as-is"
        if goal.get("target"):
            for s in self.seeds:
                for leaf in cands:
                    r = self.solve(goal, s["values"], leaf)
                    if r is not None:
                        return s, r, f"solved {leaf}={r[leaf]}"
        for s in self.seeds:
            for leaf in cands:
                for v in _domain(self.leaves[leaf]):
                    feats = dict(s["values"]); feats[leaf] = v
                    if self.ok(goal, feats)[0]:
                        return s, feats, f"set {leaf}={v}"
        start = self.evals
        for s in self.seeds:
            for l1 in list(self.leaves):
                for v1 in _domain(self.leaves[l1]):
                    base = dict(s["values"]); base[l1] = v1
                    for l2 in cands:
                        if l2 == l1:
                            continue
                        if self.evals - start > self.budget:
                            return None
                        if goal.get("target"):
                            r = self.solve(goal, base, l2)
                            if r is not None:
                                return s, r, f"set {l1}={v1}, solved {l2}={r[l2]}"
                        else:
                            for v2 in _domain(self.leaves[l2]):
                                feats = dict(base); feats[l2] = v2
                                if self.ok(goal, feats)[0]:
                                    return s, feats, f"set {l1}={v1}, {l2}={v2}"
        return None


# ---- designer

def fmt(v):
    if v is None:
        return None
    if isinstance(v, Decimal):
        v = v.normalize()
        return format(v, "f") if v == v.to_integral_value() or abs(v.as_tuple().exponent) < 12 else str(v)
    return v

def _key(feats: dict) -> str:
    return json.dumps({k: fmt(to_value(v)) for k, v in sorted(feats.items())}, ensure_ascii=False)

def conflicts_at(specs, trace) -> list[str]:
    out = []
    for spec in specs:
        if not (spec.get("table") or spec.get("overrides")):
            continue
        t = trace[spec["rule_id"]]
        hit = rows_matching(spec, {**t["inputs"], **t["lets"]})
        if hit["override"] and any(v != hit["override"][0][1] for _, v in hit["table"]):
            out.append(f"{spec['rule_id']}: special rule and table row disagree here")
        if len({str(v) for _, v in hit["table"]}) > 1:
            out.append(f"{spec['rule_id']}: several table rows match here")
    return out

def design(specs: list[dict], seeds: list[dict], unresolved_inputs: set[str] = frozenset(),
           budget: int = 20000, log=print) -> dict:
    specs = topo_order(specs)
    goals = make_goals(specs)
    s = Searcher(specs, seeds, budget=budget)
    found = {}
    for g in goals:
        found[g["id"]] = s.find(g)
    log(f"{len(goals)} goals, {sum(v is not None for v in found.values())} reachable, {s.evals} oracle runs")

    tcs, by_key = [], {}
    for g in goals:
        r = found[g["id"]]
        if r is None:
            continue
        seed, feats, how = r
        k = _key(feats)
        if k in by_key:
            continue
        tc = {"tc_id": f"TC{len(tcs)+1:03d}", "primary_goal": g["id"], "title": g["desc"],
              "seed": seed["name"], "how": how, "features": feats}
        by_key[k] = tc
        tcs.append(tc)

    for tc in tcs:
        tr = run_all(specs, tc["features"])
        tc["trace"] = tr
        tc["covers"] = [g["id"] for g in goals if _safe(g, tr, tc["features"])]
    keep, covered = [], set()
    for tc in sorted(tcs, key=lambda t: (-_is_boundary(goals, t["primary_goal"]), t["tc_id"])):
        new = set(tc["covers"]) - covered
        if _is_boundary(goals, tc["primary_goal"]) or new:
            keep.append(tc)
            covered |= set(tc["covers"])
    keep.sort(key=lambda t: t["tc_id"])
    for i, tc in enumerate(keep, 1):
        tc["tc_id"] = f"TC{i:03d}"

    leaves = leaf_inputs(specs)
    rows_expected, rows_inputs = [], []
    for tc in keep:
        tr = tc["trace"]
        flags = sorted({a for t in tr.values() for a in t["assumptions"]})
        flags += conflicts_at(specs, tr)
        flags += [g["pending"] for g in goals if g.get("pending") and g["id"] in tc["covers"]]
        tc["needs_mapping"] = sorted(n for n in unresolved_inputs if n in leaves)
        tc["status"] = "PENDING_CLARIFICATION" if flags else "READY"
        tc["flags"] = flags
        for spec in specs:
            t = tr[spec["rule_id"]]
            rows_expected.append({"tc_id": tc["tc_id"], "rule_id": spec["rule_id"], "output_field": spec["output"],
                                  "expected_value": fmt(t["result"]), "path": t["path"],
                                  "matched_row": None if t["matched"] is None else t["matched"] + 1})
        for name in leaves:
            rows_inputs.append({"tc_id": tc["tc_id"], "feature": name, "value": fmt(to_value(tc["features"].get(name))),
                                "is_null": to_value(tc["features"].get(name)) is None})

    goal_rows = []
    for g in goals:
        by = [tc["tc_id"] for tc in keep if g["id"] in tc["covers"]]
        goal_rows.append({"goal_id": g["id"], "rule_id": g["rule_id"], "kind": g["kind"], "description": g["desc"],
                          "status": "COVERED" if by else "NOT_REACHED", "tc_ids": ",".join(by)})
    final_rule = specs[-1]
    cases = [{"tc_id": tc["tc_id"], "title": tc["title"], "seed": tc["seed"], "how_built": tc["how"],
              "goals_covered": len(tc["covers"]), "status": tc["status"], "flags": " | ".join(tc["flags"]),
              "needs_input_mapping": ",".join(tc["needs_mapping"]),
              "final_output": final_rule["output"],
              "final_expected": fmt(tc["trace"][final_rule["rule_id"]]["result"])} for tc in keep]
    return {"cases": cases, "inputs": rows_inputs, "expected": rows_expected, "goals": goal_rows,
            "oracle_runs": s.evals}

def _safe(g, tr, f):
    try:
        return bool(g["check"](tr, f))
    except Exception:
        return False

def _is_boundary(goals, gid):
    return 1 if next(g for g in goals if g["id"] == gid)["kind"] == "BOUNDARY" else 0


# ---- rules_io

RULE_START = re.compile(r"^(\s*)- rule_id:")

def _hash(text: str) -> str:
    norm = "\n".join(l.rstrip() for l in text.strip().splitlines())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]

def _parse_chunk(chunk: str, issues: list, origin: str, start_line: int, rule_id: str = ""):
    lines = textwrap.dedent(chunk).splitlines()
    notes = []
    for _ in range(10):
        try:
            data = yaml.safe_load("\n".join(lines))
            return (data[0] if isinstance(data, list) else data), notes
        except yaml.YAMLError as e:
            mark = getattr(e, "problem_mark", None)
            if mark is None or mark.line >= len(lines):
                raise
            bad = lines[mark.line]
            notes.append(bad.strip())
            issues.append({"severity": "MAJOR", "type": "SYNTAX", "source": origin, "rule_id": rule_id,
                           "line": start_line + mark.line,
                           "text": f"Invalid YAML, line ignored and kept as a note: {bad.strip()}",
                           "question": "Fix the rule file (e.g. move the note into a 'notes:' or 'rounding:' field)."})
            lines[mark.line] = "# " + bad
    raise ValueError(f"cannot parse rule block starting at line {start_line} of {origin}")

def load_rule_file(text: str, origin: str = "rules.yaml") -> tuple[dict, list[dict]]:
    issues: list[dict] = []
    all_lines = text.splitlines()
    starts = [i for i, l in enumerate(all_lines) if RULE_START.match(l)]
    rules = {}
    for k, s in enumerate(starts):
        e = starts[k + 1] if k + 1 < len(starts) else len(all_lines)
        chunk = "\n".join(all_lines[s:e])
        m = re.search(r"rule_id:\s*[\"']?([\w.\-]+)", all_lines[s])
        rule, notes = _parse_chunk(chunk, issues, origin, s + 1, m.group(1) if m else "")
        rule = dict(rule)
        rule["raw_text"] = chunk
        rule["source_hash"] = _hash(chunk)
        rule["source"] = origin
        if notes:
            rule["parse_notes"] = notes
        for sr in rule.get("special_rules") or []:
            if isinstance(sr, dict) and not sr.get("condition") and not sr.get("action"):
                issues.append({"severity": "MINOR", "type": "EMPTY_SPECIAL_RULE", "source": origin,
                               "line": s + 1, "rule_id": rule["rule_id"],
                               "text": "special_rules has an empty condition/action entry.",
                               "question": "Remove it, or say how NULL inputs are handled for this rule."})
        if rule["rule_id"] in rules:
            issues.append({"severity": "MAJOR", "type": "DUPLICATE_RULE", "source": origin, "line": s + 1,
                           "rule_id": rule["rule_id"], "text": "rule_id appears twice in the file.", "question": ""})
        rules[rule["rule_id"]] = rule
    return rules, issues

def resolve_backlog(manifest: dict, read_text) -> tuple[dict, list[dict]]:
    scope, issues = {}, []
    for src in manifest["rule_sources"]:
        rules, iss = load_rule_file(read_text(src["path"]), src["path"])
        issues += iss
        wanted = src.get("rule_ids", ["*"])
        for rid, r in rules.items():
            if wanted != ["*"] and rid not in wanted:
                continue
            if src.get("mode", "base") == "override" and rid in scope:
                r["overrides_hash"] = scope[rid]["source_hash"]
            scope[rid] = r
        missing = [r for r in wanted if r != "*" and r not in rules]
        for m in missing:
            issues.append({"severity": "BLOCKER", "type": "MISSING_RULE", "source": src["path"], "rule_id": m,
                           "text": f"Backlog asks for {m} but the file does not contain it.", "question": ""})
    return scope, issues

def load_feature_dictionary(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3 or cells[0] in ("name", "") or set(cells[0]) <= {"-"}:
            continue
        out.append({"name": cells[0], "category": cells[1], "format": cells[2].lower()})
    return out


# ---- validate

def validate_compiled(rules_out: dict, raw_rules: dict[str, dict]) -> list[str]:
    errs = []
    items = rules_out.get("rules") if isinstance(rules_out, dict) else None
    if not isinstance(items, list):
        return ["top level must be {\"rules\": [...]}"]
    for spec in items:
        rid = spec.get("rule_id")
        raw = raw_rules.get(rid)
        if raw is None:
            errs.append(f"unknown rule_id {rid}")
            continue
        if spec.get("output") != raw.get("output_field"):
            errs.append(f"{rid}: output must be {raw.get('output_field')}")
        want = {m["field"] for m in raw.get("input_mapping") or []}
        got = set(spec.get("inputs", {}))
        if want != got:
            errs.append(f"{rid}: inputs differ from input_mapping (missing {sorted(want-got)}, extra {sorted(got-want)})")
        for n, m in spec.get("inputs", {}).items():
            if m.get("null") not in ("ZERO", "KEEP", "UNSPECIFIED"):
                errs.append(f"{rid}.{n}: null must be ZERO|KEEP|UNSPECIFIED")
        if not spec.get("table") and not spec.get("result"):
            errs.append(f"{rid}: needs 'table' or 'result'")
        scope = set(spec.get("inputs", {}))
        exprs = []
        for var, e in spec.get("let", []):
            exprs.append(("let " + var, e, set(scope)))
            scope.add(var)
        for k in ("overrides", "table"):
            for i, r in enumerate(spec.get(k, [])):
                exprs += [(f"{k}[{i}].when", r.get("when", ""), scope), (f"{k}[{i}].then", r.get("then", ""), scope)]
        if spec.get("result"):
            exprs.append(("result", spec["result"], scope))
        for i, st in enumerate(spec.get("post", [])):
            if "round" in st:
                if st.get("round") != "floor" or not st.get("unit"):
                    errs.append(f"{rid}: post[{i}] round must be floor with a unit")
                continue
            exprs += [(f"post[{i}].when", st.get("when", ""), scope | {"result"}),
                      (f"post[{i}].then", st.get("then", ""), scope | {"result"})]
        for where, e, sc in exprs:
            try:
                unknown = names(e) - sc
                if unknown:
                    errs.append(f"{rid}.{where}: unknown names {sorted(unknown)}")
            except DSLError as ex:
                errs.append(f"{rid}.{where}: {ex}")
    missing = set(raw_rules) - {s.get("rule_id") for s in items}
    if missing:
        errs.append(f"rules not compiled: {sorted(missing)}")
    return errs

def diff_against_reference(spec: dict, ref: dict) -> list[str]:
    out = []
    for k in ("output", "result", "default"):
        if (spec.get(k) or None) != (ref.get(k) or None):
            out.append(f"{k}: {spec.get(k)!r} vs reviewed {ref.get(k)!r}")
    for k in ("inputs", "let", "overrides", "table", "post"):
        a, b = spec.get(k) or [], ref.get(k) or []
        if k == "inputs":
            for n in set(a) | set(b):
                if (a.get(n) or {}).get("null") != (b.get(n) or {}).get("null"):
                    out.append(f"inputs.{n}.null: {(a.get(n) or {}).get('null')} vs reviewed {(b.get(n) or {}).get('null')}")
        elif len(a) != len(b):
            out.append(f"{k}: {len(a)} entries vs reviewed {len(b)}")
    return out


# ---- prompts

DSL_GUIDE = """
EXPRESSION LANGUAGE (Python-like, nothing else is allowed)
- variables: rule inputs, names you define in "let", and `result` (only inside "post")
- arithmetic + - * /, comparisons == != < <= > >=, and/or/not
- functions: MIN(a,b,...), MAX(a,b,...), IS_NULL(x), COALESCE(x,y), IN(x,[...]), NOT_IN(x,[...]), ABS(x)
- literals: numbers (write 50000000000, not 5e10), 'text', NULL
- NULL semantics: arithmetic with NULL gives NULL; any comparison with NULL is false; IN/NOT_IN on NULL are false

COMPILED RULE (JSON object)
{
  "rule_id": "...", "output": "<output_field>",
  "inputs": {"<field>": {"null": "ZERO|KEEP|UNSPECIFIED", "assume": "ZERO|KEEP" (only with UNSPECIFIED),
                          "kind": "amount|ratio|category", "values": [...] (category only)}},
  "let": [["name", "expr"], ...],                         optional intermediate values
  "overrides": [{"when": "cond", "then": "expr", "src": "special_rules[i]"}],   checked BEFORE table/result
  "table": [{"when": "cond", "then": "expr"}],            decision table, first match wins (keep source order)
  "default": "expr" or null,                              table only; null = no default stated
  "result": "expr",                                       formula (when there is no table)
  "post": [{"when": "result < 0", "then": "0", "src": "..."} | {"round": "floor", "unit": 1000000, "src": "..."}],
  "test_hints": {"negative_inputs": [...], "ignored_inputs": [...]},
  "notes": [{"severity": "BLOCKER|MAJOR|MINOR|INFO", "type": "AMBIGUOUS|CONFLICT|MISSING|REDUNDANT|NOT_OBSERVABLE",
             "text": "...", "question": "question for the BA"}]
}
"""

COMPILE_SYSTEM = f"""You translate credit-policy rules (YAML written by business analysts, partly in Vietnamese)
into a compiled JSON form that a deterministic oracle executes. You never compute numbers.

{DSL_GUIDE}
HOW TO COMPILE
1. One compiled object per rule. Copy rule_id and output_field exactly. List every input_mapping field in "inputs".
2. Null policy per input, taken ONLY from the text:
   - "coi Null = 0", "xử lý như 0", "tính như tổng = 0" -> ZERO
   - the input is a category/ratio whose NULL has its own table row -> KEEP
   - the text says nothing about NULL for that input -> UNSPECIFIED, set "assume" to the most literal reading,
     and add a note with a question. Never silently choose.
3. A special rule that returns a fixed value for an input condition (e.g. "x < 0 -> trả 0") is an override.
   A special rule on the computed value ("nếu result < 0", "kết quả < 1 triệu") is a post step, in the order
   the text implies. Rounding notes ("làm tròn xuống đến hàng triệu") are {{"round": "floor", "unit": 1000000}}.
   Text that only says "tính bình thường" adds no logic; put the inputs it mentions in test_hints.negative_inputs.
4. "Còn lại" / "khác ..." rows: write the exclusion explicitly, including NULL if the text excludes it.
5. Terms multiplied by 0 stay in the formula; list those inputs in test_hints.ignored_inputs.
6. Write a note for anything contradictory, overlapping, missing, redundant or unclear. Do not fix the policy.
7. Return JSON only: {{"rules": [ ...compiled objects... ]}}.
"""

COMPILE_EXAMPLE_IN = """- rule_id: "CACL_PRIV_LIMIT_R0001"
  output_field: "usc_limit_by_aum_l6m"
  input_mapping: [td_avg_l180d_t1, bond_avg_l180d_t1, fund_avg_l180d_t1, cdbl_avg_l180d_t1, stock_avg_l180d_t1]
  formula: "(td_avg_l180d_t1 + bond_avg_l180d_t1 + fund_avg_l180d_t1 + cdbl_avg_l180d_t1) * 0.1 + stock_avg_l180d_t1 * 0"
  special_rules:
    - {condition: "Biến input có giá trị âm", action: "Tính bình thường, không đổi dấu"}
    - {condition: "1 trong các biến td, bond, fund, cdbl Null", action: "Coi biến Null = 0 trước khi tính toán"}
    - {condition: "Tất cả các biến td, bond, fund, cdbl Null", action: "Tính như tổng AUM 6M = 0"}
    - {condition: "nếu result < 0", action: "trả usc_limit_by_aum_l6m = 0"}"""

def compile_messages(rules_yaml: str, example_out: dict, feature_names: list[str] | None = None) -> list[dict]:
    feat = ""
    if feature_names is not None:
        feat = ("\nKnown XML features (an input not in this list is probably produced by another rule set; "
                "add a MISSING note for it):\n" + ", ".join(sorted(feature_names)))
    return [
        {"role": "system", "content": COMPILE_SYSTEM},
        {"role": "user", "content": "Compile:\n" + COMPILE_EXAMPLE_IN},
        {"role": "assistant", "content": json.dumps({"rules": [example_out]}, ensure_ascii=False)},
        {"role": "user", "content": "Compile:\n" + rules_yaml + feat},
    ]

SEED_SYSTEM = """You are a senior credit-risk tester. You design realistic customer profiles (seeds) for a
limit-calculation rule set. A deterministic search will later fine-tune ONE or TWO fields of your seeds to hit
exact boundaries, and an oracle computes all expected results, so do not do arithmetic precisely:
your job is to put customers in the right REGION of each rule (which branch fires, which value wins MIN/MAX).

Return JSON only: {"seeds": [{"name": "short Vietnamese business name", "intent": "which branches/goals it aims at",
"values": {"<every leaf input>": number | "text" | null}}]}.
Give every leaf input a value (null is allowed and meaningful). Make seeds diverse: different programs,
small/large AUM, low/high income, low/high debt, NULLs, cap-binding cases."""

def seed_messages(specs: list[dict], leaves: dict, open_goals: list[str], n: int = 6) -> list[dict]:
    brief = [{k: s.get(k) for k in ("rule_id", "output", "let", "overrides", "table", "result", "post")} for s in specs]
    body = {"rules": brief, "leaf_inputs": leaves, "goals_not_reached_yet": open_goals[:80], "how_many_seeds": n}
    return [{"role": "system", "content": SEED_SYSTEM},
            {"role": "user", "content": json.dumps(body, ensure_ascii=False, default=str)}]

TITLE_SYSTEM = """Rewrite technical test-case titles into short Vietnamese titles a business tester understands
(max 120 characters), keeping rule ids and boundary numbers. Return JSON only: {"titles": {"TC001": "...", ...}}."""


# ---- manifest / delta

def read_text(path):
    return open(path, encoding="utf-8").read()


def load_manifest(path):
    return yaml.safe_load(read_text(path))


def table(manifest, name):
    return f"{manifest['output']['catalog']}.{manifest['output']['schema']}.{name}"



def write_rows(spark, rows: list[dict], table: str, mode: str = "append", extra: dict | None = None):
    from pyspark.sql.types import StructField, StructType, StringType

    rows = [dict(r, **(extra or {})) for r in rows]
    if not rows:
        return 0
    cols = []
    for r in rows:
        for c in r:
            if c not in cols:
                cols.append(c)

    def s(v):
        if v is None or (isinstance(v, float) and v != v):
            return None
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False, default=str)
        return str(v)

    data = [[s(r.get(c)) for c in cols] for r in rows]
    df = spark.createDataFrame(data, StructType([StructField(c, StringType(), True) for c in cols]))
    w = df.write.mode(mode).option("mergeSchema", "true")
    if mode == "overwrite":
        w = w.option("overwriteSchema", "true")
    w.saveAsTable(table)
    return len(rows)


# ---- llm (rmd_llm only)

@lru_cache(maxsize=1)
def get_llm():
    from rmd_llm import Connect
    return Connect(max_tokens=12000, temperature=0)


def ask_json(messages, validate=None, retries=2, **kw):
    from rmd_llm import extract_json
    msgs = list(messages)
    problem = None
    for _ in range(retries + 1):
        text = get_llm().chat(msgs, **kw).text
        try:
            data = extract_json(text)
            errors = validate(data) if validate else []
            if not errors:
                return data
            problem = "; ".join(errors)
        except ValueError as e:
            problem = str(e)
        msgs += [{"role": "assistant", "content": text},
                 {"role": "user", "content": f"Your JSON is invalid: {problem}. Return only the corrected JSON."}]
    raise ValueError(f"model did not return valid JSON: {problem}")


# ---- pipeline steps (dùng trong notebook run_backlog)

def ensure_tables(spark, manifest):
    T = lambda n: table(manifest, n)
    spark.sql(f"""CREATE TABLE IF NOT EXISTS {T('compiled_rule')} (
      rule_id STRING, source_hash STRING, source_path STRING, spec_json STRING, status STRING,
      compiled_by STRING, compiled_at TIMESTAMP, reviewed_by STRING, reviewed_at TIMESTAMP, review_note STRING)""")
    spark.sql(f"""CREATE TABLE IF NOT EXISTS {T('rule_issue')} (
      backlog_id STRING, run_at TIMESTAMP, issue_id STRING, severity STRING, type STRING, rule_id STRING,
      text STRING, question STRING, answer STRING, status STRING)""")
    spark.sql(f"""CREATE TABLE IF NOT EXISTS {T('seed_profile')} (
      backlog_id STRING, name STRING, intent STRING, values_json STRING, origin STRING, created_at TIMESTAMP)""")


def _spec_rows(spark, manifest, rules):
    best = {}
    rows = spark.table(table(manifest, "compiled_rule")).collect()
    for r in sorted(rows, key=lambda r: (r.status == "APPROVED", r.compiled_at)):
        if r.rule_id in rules and r.source_hash == rules[r.rule_id]["source_hash"]:
            best[r.rule_id] = r
    return best


def step_compile(spark, manifest, batch=4):
    import datetime
    T = lambda n: table(manifest, n)
    rules, parse_issues = resolve_backlog(manifest, read_text)
    features = load_feature_dictionary(read_text(manifest["feature_dictionary"]))
    feature_names = {f["name"]: f["category"] for f in features}

    cached = {(r.rule_id, r.source_hash) for r in spark.table(T("compiled_rule")).collect()}
    todo = [r for rid, r in rules.items() if (rid, r["source_hash"]) not in cached]
    example = json.loads(read_text(manifest["reference_spec"]))[0]
    outputs = [r["output_field"] for r in rules.values()]
    new_rows = []
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        raw = {r["rule_id"]: r for r in chunk}
        msgs = compile_messages("\n\n".join(r["raw_text"] for r in chunk), example, list(feature_names) + outputs)
        result = ask_json(msgs, validate=lambda d: validate_compiled(d, raw))
        for spec in result["rules"]:
            r = raw[spec["rule_id"]]
            spec["source_hash"] = r["source_hash"]
            new_rows.append((spec["rule_id"], r["source_hash"], r["source"], json.dumps(spec, ensure_ascii=False),
                             "DRAFT", get_llm().model_service, datetime.datetime.now(), None, None, None))
    if new_rows:
        spark.createDataFrame(new_rows, spark.table(T("compiled_rule")).schema) \
             .write.mode("append").saveAsTable(T("compiled_rule"))

    specs = [json.loads(r.spec_json) for r in _spec_rows(spark, manifest, rules).values()]
    issues = parse_issues + static_issues(specs, feature_names)
    now = datetime.datetime.now()
    rows = [(manifest["backlog_id"], now, f"I{n:03d}", i["severity"], i["type"], i.get("rule_id", ""),
             i["text"], i.get("question", ""), None, "OPEN") for n, i in enumerate(issues, 1)]
    if rows:
        spark.createDataFrame(rows, spark.table(T("rule_issue")).schema).write.mode("append").saveAsTable(T("rule_issue"))
    return {"rules": rules, "compiled": [r["rule_id"] for r in todo], "issues": issues}


def _short_ids(rule_ids):
    tails = [r.split("_")[-1] for r in rule_ids]
    return {r: (t if tails.count(t) == 1 else r) for r, t in zip(rule_ids, tails)}


def pending_approval(spark, manifest, rules):
    best = _spec_rows(spark, manifest, rules)
    short = _short_ids(list(rules))
    out = []
    for rid, r in rules.items():
        row = best.get(rid)
        if row is None or row.status != "APPROVED":
            out.append({"rule": short[rid], "rule_id": rid, "source_hash": r["source_hash"],
                        "status": row.status if row else "MISSING", "spec_json": row.spec_json if row else None})
    return out


def approve_line(pending):
    return "APPROVE = [" + ", ".join(f'"{p["rule"]}"' for p in pending if p["status"] == "DRAFT") + "]"


def _set_approved(spark, tbl, rule_id, source_hash):
    spark.sql(f"""UPDATE {tbl} SET status = 'APPROVED', reviewed_by = current_user(), reviewed_at = current_timestamp()
                  WHERE rule_id = '{rule_id}' AND source_hash = '{source_hash}' AND status = 'DRAFT'""")


def approve_specs(spark, manifest, pending, approve, just_compiled=()):
    if not approve:
        return {"approved": [], "held": [], "unknown": []}
    wanted = None if approve == "ALL" or approve == ["ALL"] else {str(a).strip() for a in approve}
    known = {p["rule"] for p in pending} | {p["rule_id"] for p in pending}
    out = {"approved": [], "held": [], "unknown": sorted((wanted or set()) - known)}
    for p in pending:
        if p["status"] != "DRAFT" or (wanted is not None and p["rule"] not in wanted and p["rule_id"] not in wanted):
            continue
        if p["rule_id"] in just_compiled:
            out["held"].append(p["rule"])
            continue
        _set_approved(spark, table(manifest, "compiled_rule"), p["rule_id"], p["source_hash"])
        out["approved"].append(p["rule"])
    return out


def load_specs(spark, manifest, rules, allow_draft=False):
    best = _spec_rows(spark, manifest, rules)
    ok = ("APPROVED", "DRAFT") if allow_draft else ("APPROVED",)
    missing = [rid for rid in rules if rid not in best or best[rid].status not in ok]
    if missing:
        raise ValueError(f"chưa duyệt: {missing}")
    return topo_order([json.loads(best[rid].spec_json) for rid in rules])


def step_design(spark, manifest, specs, make_titles=True):
    import datetime
    import uuid
    T = lambda n: table(manifest, n)
    backlog = manifest["backlog_id"]
    leaves = leaf_inputs(specs)
    unresolved = {k for k, v in (manifest.get("external_inputs") or {}).items() if v == "unresolved"}

    def check_seeds(d):
        errs = [f"seed '{s.get('name')}' thiếu {sorted(set(leaves) - set(s.get('values', {})))}"
                for s in d.get("seeds", []) if set(leaves) - set(s.get("values", {}))]
        return errs or ([] if d.get("seeds") else ["no seeds"])

    def save_seeds(items, origin):
        rows = [(backlog, s["name"], s.get("intent", ""), json.dumps(s["values"], ensure_ascii=False), origin,
                 datetime.datetime.now()) for s in items]
        spark.createDataFrame(rows, spark.table(T("seed_profile")).schema) \
             .write.mode("append").saveAsTable(T("seed_profile"))

    stored = spark.table(T("seed_profile")).where(f"backlog_id = '{backlog}'").collect()
    if stored:
        seeds = [{"name": r.name, "values": json.loads(r.values_json)} for r in stored]
    else:
        seeds = ask_json(seed_messages(specs, leaves, []), validate=check_seeds, temperature=0.3)["seeds"]
        save_seeds(seeds, "LLM")

    res = design(specs, seeds, unresolved_inputs=unresolved)
    open_goals = [g["description"] for g in res["goals"] if g["status"] != "COVERED"]
    if open_goals:
        extra = ask_json(seed_messages(specs, leaves, open_goals, n=4), validate=check_seeds, temperature=0.3)["seeds"]
        res2 = design(specs, seeds + extra, unresolved_inputs=unresolved)
        covered = lambda r: sum(g["status"] == "COVERED" for g in r["goals"])
        if covered(res2) > covered(res):
            res = res2
            save_seeds(extra, "LLM_TARGETED")

    for c in res["cases"]:
        c["title_vi"] = c["title"]
    if make_titles:
        from rmd_llm import GatewayError
        try:
            titles = ask_json([{"role": "system", "content": TITLE_SYSTEM},
                               {"role": "user", "content": json.dumps({c["tc_id"]: c["title"] for c in res["cases"]},
                                                                      ensure_ascii=False)}])
            for c in res["cases"]:
                c["title_vi"] = titles["titles"].get(c["tc_id"], c["title"])
        except (GatewayError, ValueError, KeyError) as e:
            print("bỏ qua tiêu đề:", e)

    run_id = str(uuid.uuid4())[:8]
    meta = {"backlog_id": backlog, "run_id": run_id,
            "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "rule_hashes": json.dumps({s["rule_id"]: s.get("source_hash") for s in specs}),
            "model_service": get_llm().model_service}
    for rows, name in ((res["cases"], "test_case"), (res["inputs"], "tc_feature_value"),
                       (res["expected"], "tc_expected"), (res["goals"], "tc_coverage")):
        write_rows(spark, rows, T(name), extra=meta)
    return run_id, res


def step_export(spark, manifest, run_id):
    from pyspark.sql import functions as F
    T = lambda n: table(manifest, n)
    category = {}
    for f in load_feature_dictionary(read_text(manifest["feature_dictionary"])):
        category.setdefault(f["name"], f["category"])
    rename = {k: v["feature"] for k, v in (manifest.get("external_inputs") or {}).items()
              if isinstance(v, dict) and "feature" in v}

    long = spark.table(T("tc_feature_value")).where(F.col("run_id") == run_id).toPandas()
    long["feature"] = long["feature"].replace(rename)
    long["category"] = long["feature"].map(category).fillna("UNMAPPED")
    unmapped = sorted(long.loc[long.category == "UNMAPPED", "feature"].unique())

    tables = []
    for cat, part in long[long.category != "UNMAPPED"].groupby("category"):
        wide = part.pivot(index="tc_id", columns="feature", values="value").reset_index()
        name = T(f"tc_features_{cat.lower()}")
        write_rows(spark, wide.to_dict("records"), name, mode="overwrite", extra={"run_id": run_id})
        tables.append(name)

    exp = (spark.table(T("tc_expected")).where(F.col("run_id") == run_id)
           .groupBy("tc_id").pivot("output_field").agg(F.first("expected_value")))
    exp.write.mode("overwrite").option("overwriteSchema", "true").saveAsTable(T("tc_expected_wide"))
    tables.append(T("tc_expected_wide"))
    return {"tables": tables, "unmapped": unmapped}
