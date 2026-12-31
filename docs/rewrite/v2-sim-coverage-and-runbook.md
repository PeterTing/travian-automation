# v2 離線模擬環境覆蓋率與上線手冊

最後更新：2026-12-31（台北時間 UTC+8）

## 1. 遊戲數值驗證狀態（`rog.x1.asia.travian.com`，純讀取驗證）

| 機制 | 驗證方式 | 樣本數 | 誤差 | 狀態 |
|---|---|---:|---|---|
| 6 族全兵種（羅馬/日耳曼/高盧/埃及/匈奴/斯巴達 `t1..t8`）＋自然界 10 動物 | 純讀取官方遊戲內百科 API `/api/v1/manual/troop/{id}`（2026-12-31 21:32 CST） | 58 單位 | 0%（全欄位精確一致，已同步修正 `travian/v2/rules.py` 與 `travian/sim/constants.py`） | **可信** |
| 移動時間（含環形地圖 wrap-around 與競技場加成） | 比對 `troop_ledger.dispatches` 真實來回秒數 | 300 筆 | 99.0% exact，MAPE 0.339% | **可信** |
| 戰報原始派兵負重與搶奪上限 | 純讀取 `/report?id=...`（2026-12-31 21:30 CST），以戰報 `sent_row - lost_row` 驗證 `carry_capacity` | 30 筆 | 30/30 exact（100.0%），MAE=0.00，MAPE=0.000%，`haul > pred_cap` 違規 0 | **可信** |
| 綠洲戰鬥與清兵戰損（T4.6 公式） | 與 `travian/modules/oasis_combat.py` 逐案交叉驗證 | 10 案 | 100.0% exact，MAE=0.00 | **可信** |
| 綠洲動物重生速率 | 稽核 `oasis_cache.sqlite3`（360 筆僅覆寫最新快照）、`dead_farms.sqlite3`（0 筆綠洲）、`/tmp/travian-bot.log`（無時間戳） | 0 組時間序列 | 無法擬合；暫用假設值 1.6 隻/hr | **不可信（缺歷史時間序列）** |
| 斯巴達城牆防禦公式 | 官方遊戲內百科未公開精確乘數，暫用近似 `+2%/lv` | — | — | **不確定** |

> 補齊綠洲動物重生擬合所需資料：在 `oasis_cache.sqlite3` 新增歷史快照表 `oasis_animal_history(x, y, observed_at, oasis_type, animals_json, source)`，並在 `report_collector` 記錄綠洲戰報的擊殺動物明細與時間戳。

## 2. Repo 現有 v1 功能 vs 模擬環境與測試覆蓋率

### A. Repo 現有功能（已盤點 `travian/automations/` 與 `travian/modules/`）

| v1 功能 | Repo 原始模組 | 模擬環境對應 | 測試對應 | 說明 |
|---|---|---|---|---|
| 羊單效率與兵力配置（含 111/11、`attack<60>=2`、整張清單關閉） | `travian/automations/farm_list.py`、`farm_trim.py`、`travian/v2/list_organizer.py` | `TravianSimWorld` + `SimGamePage` + `scenarios.py` | `tests/test_v2_list_organizer.py`、`test_sim_full_coverage.py` | 完整 12–36 週期端到端驗證 |
| 強力收羊（高滿包目標與高效率收割最佳化） | `travian/modules/manual_farm_optimizer.py` | `SimDeadFarm` 資源累積與滿包模擬 + `ListOrganizer` 效率排序 | `tests/test_manual_farm_optimizer.py`、`test_sim_full_coverage.py` | 已有獨立單元測試與模擬器搶奪回饋 |
| 找死羊（`map.sql` diff 找不活躍玩家） | `travian/automations/dead_farm.py`、`travian/v2/dead_farm_finder.py` | `SimDeadFarm` + `world.py` 地圖快照／人口停滯 | `tests/test_v2_dead_farm_finder.py`、`test_dead_farm*.py` | 完整模擬 |
| 自動偵查（`待偵查` 清單與偵查戰報解析） | `travian/automations/dead_farm.py`、`travian/modules/scout_parser.py` | `ScoutSubsystem`（`travian/sim/subsystems.py`） | `tests/test_sim_full_coverage.py`、`test_scout*.py` | 完整模擬（含城牆／皇宮／資源） |
| 投石拆除（拆牆、拆皇宮／行宮後交回羊單） | `travian/automations/dead_farm.py`、`travian/v2/demolisher.py` | `DemolisherSubsystem`（`travian/sim/subsystems.py`） | `tests/test_v2_demolisher.py`、`test_sim_full_coverage.py` | 完整模擬 |
| 綠洲清兵與停火恢復閘門 | `travian/automations/oasis_clear.py`、`travian/v2/ceasefire.py`、`orchestrator.py` | `SimOasis` + `simulate_ceasefire_respawn` + `run_ceasefire_recovery` | `tests/test_v2_ceasefire_and_cutover_resume.py`、`test_sim_full_coverage.py` | 完整模擬（含競爭對手搶洲） |
| 戰報收集器（`report_collector`） | `travian/automations/report_collector.py` | `world.reports` + `ReportCollectorSubsystem` | `tests/test_report_collector.py`、`test_sim_full_coverage.py` | 完整模擬 |
| 兵力帳本（`troop_ledger`） | `travian/modules/troop_ledger.py` | `SimVillage.home_troops` / `in_transit_troops` + `WriteGateway` | `tests/test_troop_ledger.py`、`test_v2_write_gateway.py` | 完整模擬 |
| 競爭對手搶綠洲（C 國／鄰近玩家） | —（真實地圖 `map.sql` 推論） | `travian/sim/competitors.py`（`infer_competitors_from_map`） | `tests/test_sim_full_coverage.py` | 以真實地圖與空洲率推論 12 個鄰近競爭者 |
| 自動建造 | `travian/automations/build.py` | `BuildSubsystem`（`travian/sim/subsystems.py`） | `tests/test_sim_full_coverage.py` | 已具資源扣減與等級升級模擬（未接實際瀏覽器 DOM） |
| 自動訓練兵力 | `travian/modules/training.py` | `TrainingSubsystem`（`travian/sim/subsystems.py`） | `tests/test_sim_full_coverage.py` | 已具造兵佇列與返村入帳模擬（未接實際瀏覽器 DOM） |
| 英雄冒險與狀態 | `travian/automations/adventure.py` | `HeroSubsystem`（`travian/sim/subsystems.py`） | `tests/test_sim_full_coverage.py` | 已具血量／冒險獎勵模擬（未接實際瀏覽器 DOM） |
| 慶典（文化點數） | `travian/modules/celebration.py` | `CelebrationSubsystem`（`travian/sim/subsystems.py`） | `tests/test_sim_full_coverage.py` | 已具資源扣減與 CP 增加模擬 |
| 每日任務領獎 | `travian/automations/tasks.py` | `DailyTasksSubsystem`（`travian/sim/subsystems.py`） | `tests/test_sim_full_coverage.py` | 已具任務完成與獎勵入帳模擬 |
| Telegram 通知與異常回報 | `travian/modules/telegram.py`、`travian/v2/patrol.py` | `NotificationSubsystem` + `Patrol` | `tests/test_v2_patrol.py`、`test_sim_full_coverage.py` | 已具事件紀錄與巡檢告警驗證 |

### B. 未來擴充預留（Repo 目前無此功能）

| 子系統 | 模擬介面 | 狀態 |
|---|---|---|
| 市場資源平衡（自動轉運） | `MarketSubsystem`（`travian/sim/subsystems.py`） | **預留**（repo 目前無此功能） |
| 防守與來襲警報（閃兵／聯防） | `DefenseAlertSubsystem`（`travian/sim/subsystems.py`） | **預留**（repo 目前無此功能） |
| 征服與開分村（開拓者／參議員） | `ExpansionSubsystem`（`travian/sim/subsystems.py`） | **預留**（repo 目前無此功能） |
| 聯盟外交互動（停戰／敵對名單同步） | `AllianceSubsystem`（`travian/sim/subsystems.py`） | **預留**（repo 目前無此功能） |

## 3. 上線模式建議（`baseline` vs `same_unit`）

在載入真實 `v1_intel_ro.json`（301 筆歷史 `raid_stats`）的 36 週期模擬中：
- **Phase 1（停火後前 12 週期 / 2.2 小時）**：`baseline` 死羊收益 **54,283.6 res/hr** vs `same_unit` **5,675.0 res/hr**（9.6 倍）。
- **Phase 2（穩態第 13–36 週期 / 4.4 小時）**：`baseline` 死羊收益 **132,507.7 res/hr** vs `same_unit` **46,176.6 res/hr**（2.87 倍）。
- **原因**：`same_unit` 依歷史小波次或缺失 `raid_stats` 將大量死羊列縮到 `1–5` 隻，導致單波負重過低、吃不下停火累積與穩態產量；`baseline` 保留原有效兵力、嚴守 `attack<60>=2` 與綠洲 `111/11`，並依效率把 `#2237` 的 5 列超遠低效列整張關閉於 `v2-dead-e0-5-tail`。
- **結論**：**正式上線建議先採用 `baseline` 模式**，待 `report_collector` 滿包率回饋機制完善後再評估動態縮放模式。
