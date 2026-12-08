# Databricks notebook source
# MAGIC %md
# MAGIC # 04 · Rule thay đổi: test case nào đổi kết quả, cần thêm test case nào

# COMMAND ----------

# MAGIC %pip install pyyaml --quiet

# COMMAND ----------

MANIFEST = "/Volumes/risk_qa/test_agent/files/backlogs/BL-USC-LIMIT-002.yaml"
BASELINE_RUN_ID = ""

# COMMAND ----------

import os, sys, json, importlib
_p = dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get()
sys.path.insert(0, os.path.dirname(_p if _p.startswith("/Workspace") else "/Workspace" + _p))
import tcagent as tc
importlib.reload(tc)
import pandas as pd
from pyspark.sql import functions as F

manifest = tc.load_manifest(MANIFEST)
T = lambda name: tc.table(manifest, name)
assert BASELINE_RUN_ID, "điền BASELINE_RUN_ID (run_id của bộ regression cần kiểm lại)"

rules, _ = tc.resolve_backlog(manifest, tc.read_text)
specs = tc.load_specs(spark, manifest, rules)

# COMMAND ----------

old_in = spark.table(T("tc_feature_value")).where(F.col("run_id") == BASELINE_RUN_ID).toPandas()
old_exp = spark.table(T("tc_expected")).where(F.col("run_id") == BASELINE_RUN_ID).toPandas()
profiles = {tc_id: {r.feature: (None if r.is_null in (True, "True") else r.value) for r in g.itertuples()}
            for tc_id, g in old_in.groupby("tc_id")}

changes = []
for tc_id, feats in profiles.items():
    tr = tc.run_all(specs, feats)
    for s in specs:
        new = tc.fmt(tr[s["rule_id"]]["result"])
        old = old_exp[(old_exp.tc_id == tc_id) & (old_exp.output_field == s["output"])]["expected_value"]
        old = old.iloc[0] if len(old) else None
        if str(old) != str(new):
            changes.append({"tc_id": tc_id, "output_field": s["output"], "old_expected": old, "new_expected": new})
print(f"{len({c['tc_id'] for c in changes})}/{len(profiles)} test case đổi kết quả kỳ vọng")
if changes:
    display(pd.DataFrame(changes))

# COMMAND ----------

seeds = [{"name": f"regression {k}", "values": v} for k, v in profiles.items()]
res = tc.design(specs, seeds)
print(len(res["cases"]), "cases,", sum(g["status"] != "COVERED" for g in res["goals"]), "goals chưa đạt")
display(pd.DataFrame(res["cases"]))
