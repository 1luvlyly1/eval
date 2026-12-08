# Databricks notebook source
# MAGIC %md
# MAGIC # 00 · Smoke test (không ghi bảng nào)

# COMMAND ----------

# MAGIC %pip install /Volumes/analytics_ai/rmd_bau/libs/rmd_llm-0.1.0-py3-none-any.whl pyyaml --quiet

# COMMAND ----------

MANIFEST = "/Volumes/risk_qa/test_agent/files/backlogs/BL-USC-LIMIT-001.yaml"
CALL_LLM = True

# COMMAND ----------

import os, sys, json, importlib
_p = dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get()
sys.path.insert(0, os.path.dirname(_p if _p.startswith("/Workspace") else "/Workspace" + _p))
import tcagent as tc
importlib.reload(tc)
import pandas as pd
from decimal import Decimal as D

manifest = tc.load_manifest(MANIFEST)
SPEC = json.loads(tc.read_text(manifest["reference_spec"]))
SEEDS = json.loads(tc.read_text(manifest["example_seeds"]))

# COMMAND ----------

# MAGIC %md ### 1 · Oracle

# COMMAND ----------

BASE = {"td_avg_l180d_t1": 2e9, "bond_avg_l180d_t1": 5e8, "fund_avg_l180d_t1": 3e8, "cdbl_avg_l180d_t1": 2e8,
        "stock_avg_l180d_t1": 1e8, "td_avg_l90d_t1": 2.2e9, "bond_avg_l90d_t1": 5e8, "fund_avg_l90d_t1": 2e8,
        "cdbl_avg_l90d_t1": 1e8, "stock_avg_l90d_t1": 1e8, "casa_avg_l90d_t1": 5e8,
        "max_cc_limit_other_fis_cic_s11t": 2e8, "final_income": 6e7, "total_monthly_payment": 1e7,
        "priority_program": "AUM", "pd": 0.01}


def out(feats, rule):
    return tc.run_all(SPEC, feats)[f"CACL_PRIV_LIMIT_{rule}"]["result"]


got = {t["output"]: t["result"] for t in tc.run_all(SPEC, BASE).values()}
assert got["usc_limit_by_aum_l6m"] == D("300000000")
assert got["usc_limit_by_aum_l3m"] == D("150000000")
assert got["benchmark_multiplier"] == 1
assert got["usc_limit_by_benchmarking"] == D("200000000")
assert got["max_usc_limit_by_remaining_repayment"] == D("940000000")
assert got["min_usc_limit_by_rating"] == D("500000000")
assert got["available_usc_limit"] == D("300000000")
assert got["max_usc_limit_by_private_customer"] == D("10000000000")
assert got["max_usc_limit_fn_normal"] == D("500000000")

r = dict(BASE, priority_program=None, max_cc_limit_other_fis_cic_s11t=0, final_income=1e9,
         td_avg_l180d_t1=309999990, bond_avg_l180d_t1=0, fund_avg_l180d_t1=0, cdbl_avg_l180d_t1=0,
         td_avg_l90d_t1=0, bond_avg_l90d_t1=0, fund_avg_l90d_t1=0, cdbl_avg_l90d_t1=0)
assert out(r, "R0001") == D("30999999") and out(r, "R0009") == D("30000000")

assert out(dict(BASE, td_avg_l180d_t1=9e9 - 1), "R0003") == 1
assert out(dict(BASE, td_avg_l180d_t1=9e9), "R0003") == D("1.1")
assert out(dict(BASE, td_avg_l180d_t1=None, bond_avg_l180d_t1=None, fund_avg_l180d_t1=None, cdbl_avg_l180d_t1=None), "R0003") == 0
assert out(dict(BASE, max_cc_limit_other_fis_cic_s11t=-5), "R0004") == 0
assert out(dict(BASE, pd=0.0427), "R0006") == D("400000000")
assert out(dict(BASE, pd=0.04271), "R0006") == 0
assert out(dict(BASE, pd=None), "R0006") == D("400000000")
assert out(dict(BASE, priority_program="PREMIER"), "R0006") == D("300000000")
assert out(dict(BASE, priority_program=None), "R0006") == 0
print("oracle ok")

# COMMAND ----------

# MAGIC %md ### 2 · ask_json với FakeLLM (không gọi model thật)

# COMMAND ----------

from rmd_llm import ChatResponse


class FakeLLM:
    model_service = "test.test.fake"

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def chat(self, messages, **kw):
        self.calls.append(list(messages))
        return ChatResponse(text=self.replies.pop(0), model="test")


_real = tc.get_llm
try:
    fake = FakeLLM(["not json", '{"ok": true}'])
    tc.get_llm = lambda: fake
    assert tc.ask_json([{"role": "user", "content": "x"}]) == {"ok": True} and len(fake.calls) == 2

    fake = FakeLLM(['{"rules": []}', '{"rules": [1]}'])
    tc.get_llm = lambda: fake
    assert tc.ask_json([{"role": "user", "content": "x"}], validate=lambda d: [] if d["rules"] else ["empty"]) == {"rules": [1]}

    fake = FakeLLM(["x", "y", "z"])
    tc.get_llm = lambda: fake
    try:
        tc.ask_json([{"role": "user", "content": "x"}])
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
finally:
    tc.get_llm = _real
print("ask_json ok")

# COMMAND ----------

# MAGIC %md ### 3 · Đọc rule từ Volume + kiểm tra tĩnh

# COMMAND ----------

rules, parse_issues = tc.resolve_backlog(manifest, tc.read_text)
features = tc.load_feature_dictionary(tc.read_text(manifest["feature_dictionary"]))
ref_specs = [s for s in SPEC if s["rule_id"] in rules]
issues = parse_issues + tc.static_issues(ref_specs, {f["name"]: f["category"] for f in features})
print(len(rules), "rules,", len(features), "features")
display(pd.DataFrame(issues)[["severity", "type", "rule_id", "text", "question"]])

# COMMAND ----------

# MAGIC %md ### 4 · Sinh kịch bản không dùng LLM (~1 phút)

# COMMAND ----------

unresolved = {k for k, v in (manifest.get("external_inputs") or {}).items() if v == "unresolved"}
res = tc.design(ref_specs, SEEDS, unresolved_inputs=unresolved)
print(len(res["cases"]), "cases,", sum(g["status"] == "COVERED" for g in res["goals"]), "/", len(res["goals"]), "goals")
display(pd.DataFrame(res["cases"]))
display(pd.DataFrame([g for g in res["goals"] if g["status"] != "COVERED"]))

# COMMAND ----------

# MAGIC %md ### 5 · Kết nối model qua rmd_llm

# COMMAND ----------

if CALL_LLM:
    from rmd_llm import CallModel
    CallModel().test_connection()
    print(tc.get_llm().info())

# COMMAND ----------

# MAGIC %md ### 6 · Prompt compile có ra đúng spec đã duyệt (R0003, R0006)?

# COMMAND ----------

if CALL_LLM:
    pick = [r for r in ("CACL_PRIV_LIMIT_R0003", "CACL_PRIV_LIMIT_R0006") if r in rules]
    raw = {r: rules[r] for r in pick}
    msgs = tc.compile_messages("\n\n".join(rules[r]["raw_text"] for r in pick), SPEC[0], [f["name"] for f in features])
    result = tc.ask_json(msgs, validate=lambda d: tc.validate_compiled(d, raw))
    ref = {s["rule_id"]: s for s in ref_specs}
    for spec in result["rules"]:
        diff = tc.diff_against_reference(spec, ref[spec["rule_id"]])
        print(spec["rule_id"], "khớp spec đã duyệt" if not diff else "khác:")
        for x in diff:
            print("   ", x)
        print("   model ghi chú:", [n.get("text") for n in spec.get("notes", [])])
