# 报表漏号诊断（可复跑）

同一站（S1）两年日表合并报告：每年先按时间取 10 条，再按评分取全局前 3。
两份上线前报表都少了报表编号 `X` 的一条记录，但根因不同。

## 复跑

```bash
python3 diagnosis/run_diagnosis.py   # 从仓库根目录运行
```

产物：`diagnosis/diagnosis_log.txt`（每步真实 SQL、ORDER BY/LIMIT 位置、结果行）。
库表为内存 SQLite，脚本不修改 PyPika 库本身。

## 数据

`daily_reports(station, event_id, report_no, day, score, year)`，每年 12 行。
`event_id` 是唯一源事件键。`X` 有两个源事件：`E2024-001` 与 `E2025-001`（评分均 99）。

## 结论

- **报表 1（LIMIT 位置错）**：`ORDER BY day LIMIT 10` 写在合并后的 UNION 之外，
  2025 年全部候选（含 `E2025-001` / X,99）在评分前被限量裁掉。
- **报表 2（UNION 去重）**：每年确实各取 10 条（LIMIT 在子查询内），但普通
  `UNION` 把投影同为 `(X, 99)` 的 `E2024-001` 与 `E2025-001` 压成一行，
  `E2025-001` 在入选后被去重吞掉（UNION ALL 20 行 vs UNION 19 行）。
- 诊断去重时未改动原 UNION 投影（未把年份/事件键塞进去），只用旁路查询
  （计数对比 + 按键连接）定位被压掉的行。
- 2×2 控制（限量位置 × 去重口径）中，仅「分年限量 + UNION ALL」得到正确的
  `[X, X, Y]`；两个 99 分并列由 `event_id` 次序解释（E2024-001 先于 E2025-001）。
