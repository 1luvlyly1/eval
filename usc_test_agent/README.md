# USC test agent

Agent dùng LLM để dịch rule thành spec. Sau đó code sinh kịch bản test và tính kết quả kỳ vọng bằng oracle (LLM không ghi con số expected nào). Kết quả được ghi ra bảng Delta để bước điền XML hiện có đọc vào.

## 1. File và nơi đặt

| File trong repo | Đặt ở Databricks | Cách tạo |
|---|---|---|
| `tcagent.py` | Workspace: `/Users/<email>/usc_test_agent/tcagent.py` | Create → **File**, đặt tên `tcagent.py`, dán nội dung (phải là *File*, không phải Notebook) |
| `run_backlog.py`, `00_smoke_test.py`, `04_policy_change_impact.py` | cùng thư mục với `tcagent.py` | Import → File, chọn file `.py` (Databricks tự tách cell nhờ các dòng `# COMMAND ----------`) |
| `volume/backlogs/BL-USC-LIMIT-001.yaml` | `/Volumes/risk_qa/test_agent/files/backlogs/` | Upload to volume |
| `volume/reference/usc_limit_compiled_spec.json`, `seeds_example.json` | `/Volumes/risk_qa/test_agent/files/reference/` | Upload to volume |
| file rule của bạn | `/Volumes/risk_qa/test_agent/files/rules/legacy/usc_limit_calculation.yaml` | Upload, đổi tên |
| file feature của bạn | `/Volumes/risk_qa/test_agent/files/reference/feature.txt` | Upload |

- Nếu dùng catalog, schema hoặc volume khác thì sửa các đường dẫn trong file manifest `.yaml` và biến `MANIFEST` ở đầu mỗi notebook.
- Không tạo notebook mới rồi dán code vào một cell. Làm vậy các cell `%pip` sẽ không chạy.
- Nếu workspace kết nối được GitHub thì có cách nhanh hơn: Create → Git folder → URL repo, khỏi phải copy từng file.

## 2. Vận hành

Mỗi backlog chỉ cần chạy một notebook là **`run_backlog`**:
1. Tạo manifest cho backlog: copy `BL-USC-LIMIT-001.yaml`, sửa `backlog_id`, `rule_sources` và `rule_ids`, rồi upload vào `backlogs/`.
2. Mở `run_backlog`, sửa `MANIFEST` trong cell cấu hình, bấm **Run all**. Notebook chạy 4 bước:
   - Bước 1: dịch các rule mới hoặc đã sửa (rule đã có spec thì bỏ qua) và ghi `rule_issue`.
   - Bước 2: nếu còn spec chưa duyệt, notebook **dừng**. Nó hiển thị bảng spec chờ duyệt và in sẵn một dòng `APPROVE = ["R0001", ...]`. Đọc spec, copy dòng đó vào cell cấu hình, xoá rule chưa đồng ý, rồi bấm **Run all** lại. Rule nào chưa có trong `APPROVE` thì notebook vẫn dừng và chỉ hỏi lại rule đó. Spec vừa dịch trong chính lần chạy hiện tại không bao giờ được duyệt ngay, kể cả khi `APPROVE = "ALL"`.
   - Bước 3: sinh test case và kết quả kỳ vọng, ghi vào `test_case`, `tc_feature_value`, `tc_expected`, `tc_coverage`, kèm `RUN_ID`.
   - Bước 4: xuất `tc_features_<category>` và `tc_expected_wide` cho bước điền XML.

Cấu hình trong `run_backlog`:
- `MANIFEST`: đường dẫn file manifest của backlog.
- `APPROVE`: danh sách rule đồng ý duyệt (`[]` là chưa duyệt; `"ALL"` là duyệt mọi spec đang chờ, trừ spec vừa dịch). Xoá giá trị này khi chuyển sang backlog khác.
- `ALLOW_DRAFT = True`: chạy thử khi chưa duyệt spec.
- `MAKE_TITLES = False`: không gọi LLM để viết tiêu đề tiếng Việt.

Notebook khác:
- `00_smoke_test`: chỉ chạy sau khi deploy hoặc cập nhật code hay `rmd_llm`.
- `04_policy_change_impact`: dùng khi backlog sửa rule. Điền `MANIFEST` của backlog mới và `BASELINE_RUN_ID` của bộ regression cũ. Notebook chỉ hiển thị kết quả, không ghi bảng.

Cluster cần có Unity Catalog (DBR 13.3+) hoặc dùng serverless.

Quyền cần có:
- EXECUTE trên model service;
- đọc `/Volumes/analytics_ai/rmd_bau/libs/`;
- tạo bảng trong schema;
- đọc/ghi Volume.

Gọi model: chỉ qua `rmd_llm` (`get_llm()` trong `tcagent.py`), không ghi tên service trong code.
