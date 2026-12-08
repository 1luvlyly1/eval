# Databricks notebook source
# MAGIC %md
# MAGIC # Chạy test cho một backlog
# MAGIC Sửa `MANIFEST` rồi **Run all**. Nếu còn spec chờ duyệt, notebook dừng ở bước 2 và in sẵn dòng `APPROVE = [...]`: đọc spec, copy dòng đó vào cell cấu hình (xoá rule chưa đồng ý) rồi **Run all** lại.

# COMMAND ----------

# MAGIC %pip install /Volumes/analytics_ai/rmd_bau/libs/rmd_llm-0.1.0-py3-none-any.whl pyyaml --quiet

# COMMAND ----------

MANIFEST = "/Volumes/risk_qa/test_agent/files/backlogs/BL-USC-LIMIT-001.yaml"
APPROVE = []
ALLOW_DRAFT = False
MAKE_TITLES = True

# COMMAND ----------

import os, sys, importlib
_p = dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get()
sys.path.insert(0, os.path.dirname(_p if _p.startswith("/Workspace") else "/Workspace" + _p))
import tcagent as tc
importlib.reload(tc)
import pandas as pd

manifest = tc.load_manifest(MANIFEST)
tc.ensure_tables(spark, manifest)
print("backlog:", manifest["backlog_id"])

# COMMAND ----------

# MAGIC %md ### Bước 1 · Dịch rule (chỉ rule mới hoặc đã sửa)

# COMMAND ----------

step1 = tc.step_compile(spark, manifest)
print(len(step1["rules"]), "rules; vừa dịch:", step1["compiled"] or "không có (đã có spec)")
display(pd.DataFrame(step1["issues"])[["severity", "type", "rule_id", "text", "question"]])

# COMMAND ----------

# MAGIC %md ### Bước 2 · Kiểm tra duyệt spec

# COMMAND ----------

pending = tc.pending_approval(spark, manifest, step1["rules"])
if pending and APPROVE:
    done = tc.approve_specs(spark, manifest, pending, APPROVE, just_compiled=step1["compiled"])
    if done["approved"]:
        print("Đã duyệt:", ", ".join(done["approved"]))
    if done["held"]:
        print("Chưa duyệt vì vừa dịch trong lần chạy này, cần đọc trước:", ", ".join(done["held"]))
    if done["unknown"]:
        print("Không có trong danh sách chờ duyệt:", ", ".join(done["unknown"]))
    pending = tc.pending_approval(spark, manifest, step1["rules"])

if pending and not ALLOW_DRAFT:
    display(pd.DataFrame(pending)[["rule", "status", "spec_json"]])
    print("Spec chờ duyệt ở bảng trên. Copy dòng dưới vào cell cấu hình, xoá rule chưa đồng ý, rồi Run all lại:\n")
    print(tc.approve_line(pending))
    dbutils.notebook.exit(f"Dừng: {len(pending)} spec chờ duyệt")
print("Tất cả spec đã duyệt" if not pending else f"ALLOW_DRAFT: chạy với {len(pending)} spec chưa duyệt")

# COMMAND ----------

# MAGIC %md ### Bước 3 · Sinh kịch bản test và kết quả kỳ vọng

# COMMAND ----------

specs = tc.load_specs(spark, manifest, step1["rules"], allow_draft=ALLOW_DRAFT)
RUN_ID, res = tc.step_design(spark, manifest, specs, make_titles=MAKE_TITLES)
covered = sum(g["status"] == "COVERED" for g in res["goals"])
print(f"RUN_ID = {RUN_ID} · {len(res['cases'])} test case · coverage {covered}/{len(res['goals'])}")
display(pd.DataFrame(res["cases"]))

# COMMAND ----------

# MAGIC %md ### Bước 4 · Xuất bảng feature cho bước điền XML

# COMMAND ----------

step4 = tc.step_export(spark, manifest, RUN_ID)
print("Bảng:", *step4["tables"], sep="\n  ")
if step4["unmapped"]:
    print("Chưa xuất (chưa có feature XML, xem external_inputs trong manifest):", step4["unmapped"])
display(spark.table(step4["tables"][-1]))
