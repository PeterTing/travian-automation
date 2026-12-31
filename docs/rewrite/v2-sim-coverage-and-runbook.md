# Travian v2 離線高擬真模擬器覆蓋率表與停火後重新上線 Runbook

> 更新時間：2026-12-31 21:15 Asia/Taipei (UTC+8)
> 分支：`rewrite/v2` / `feat/dead-farm-auto`
> 狀態：停火期間純離線完成修正與模擬驗證，VM `travian-automation.service` 保持 `inactive`，零遊戲寫入。

---

## 1. 全功能模擬覆蓋率表（功能 → 模組 → 模擬機制 → 測試 → 狀態）

| 功能分類 | Repo 模組 | 模擬機制（`travian/sim/`） | 整合測試 | 狀態 |
|---|---|---|---|---|
| **Start all 專用通道** | `v2/sender.py`, `v2/live_runner.py`, `modules/farm_send.py` | `SimGamePage.press_start_all` + `TravianSimWorld.dispatch_movement`（含兵力不足拒派與讀回驗證） | `test_sim_full_coverage.py`, `scenarios.py` 12 週期 | ✅ 已完成 |
| **羊單編排／預算／分級** | `v2/list_organizer.py`, `v2/budget_loader.py`, `v2/efficiency.py`, `modules/farm_tier.py`, `modules/troop_ledger.py` | `TravianSimWorld` 穩態兵力、來回時間（TS + 神器）、零混合清單檢查 | `test_sim_full_coverage.py`, `scenarios.py` 12 週期 | ✅ 已完成 |
| **綠洲正規化（分批可續跑）** | `v2/oasis_normalization.py`, `v2/write_gateway.py`, `v2/orchestrator.py` | `SimGamePage.edit_slot_troops` + 持久化 ledger 斷點續跑 | `test_v2_ceasefire_and_cutover_resume.py` | ✅ 已完成 |
| **綠洲清兵與停火恢復** | `v2/ceasefire.py`, `v2/clearing_plan.py`, `modules/oasis_combat.py`, `automations/oasis_clear.py` | `simulate_normal_combat` + 動物重生 + 停火後最小 standing capacity 防呆 + `recovery_ready` 閘門 | `test_v2_ceasefire_and_cutover_resume.py`, `test_sim_full_coverage.py` | ✅ 已完成 |
| **紅／黃劍隔離與連坐** | `v2/quarantine.py`, `modules/dead_farm_player_pause.py`, `modules/farm_disposition.py` | `simulate_raid_combat` 產出 green/yellow/red 劍、`inject_event_sudden_defenders`、`inject_event_conquest` | `test_sim_full_coverage.py`, `test_v2_roles_and_lifecycle.py` | ✅ 已完成 |
| **找死羊與雙波偵查** | `v2/scouter.py`, `modules/dead_farm_map.py`, `modules/dead_farm_scout.py`, `modules/observation_scout.py` | `simulate_scout`（資源＋防禦雙波）、`generate_random_dead_farms`、24h 冷卻防重複偵查 | `test_v2_ceasefire_and_cutover_resume.py`, `test_sim_full_coverage.py` | ✅ 已完成 |
| **投石／衝車拆除** | `v2/demolisher.py`, `modules/dead_farm_catapult.py` | `SimMovement(kind="demolish")` 拆除城牆／行宮，禁拆 KOALA、允許 Natars | `test_v2_ceasefire_and_cutover_resume.py`, `test_sim_full_coverage.py` | ✅ 已完成 |
| **多玩家綠洲競爭模型** | `sim/competitors.py`, `modules/oasis_cache.py` | 由真實 `map.sql` 鄰近玩家＋`oasis_cache.sqlite3` 空洲率推估競爭者並模擬搶動物 | `test_sim_full_coverage.py`, `scenarios.py` | ✅ 已完成 |
| **巡檢與戰報蒐集** | `v2/patrol.py`, `v2/invariants.py`, `modules/patrol.py`, `modules/report_collector.py` | `world.reports` 結構化戰報＋每週期全不變量檢查 | `test_v2_ceasefire_and_cutover_resume.py`, `scenarios.py` | ✅ 已完成 |
| **建造佇列** | `automations/build.py`, `modules/buildings.py` | `ConstructionSubsystem`（可插拔子系統） | `test_sim_full_coverage.py` | ✅ 子系統就緒（頁面 UI 層未串） |
| **兵營／馬廄訓練** | `modules/training.py` | `TrainingSubsystem`（可插拔子系統，完成時入帳 home/total troops） | `test_sim_full_coverage.py` | ✅ 子系統就緒（頁面 UI 層未串） |
| **英雄冒險** | `automations/adventure.py`, `modules/adventures.py` | `HeroAdventureSubsystem`（HP、耗時、完成計數） | `test_sim_full_coverage.py` | ✅ 子系統就緒 |
| **市政廳慶典** | `modules/celebration.py` | `CelebrationSubsystem`（CP 與持續時間） | `test_sim_full_coverage.py` | ✅ 子系統就緒 |
| **每日任務領獎** | `automations/tasks.py`, `modules/tasks.py` | `TasksSubsystem` | `test_sim_full_coverage.py` | ✅ 子系統就緒 |
| **Telegram 通知** | `modules/telegram.py` | `NotificationSubsystem`（記憶體事件槽） | `test_sim_full_coverage.py` | ✅ 子系統就緒 |
| **未來擴充點（市場／防守警報／擴張／聯盟）** | — | `MarketSubsystem`, `DefenseAlertSubsystem`, `ExpansionSubsystem`, `AllianceSubsystem`（均繼承 `SimSubsystem`） | `test_sim_full_coverage.py` | ✅ 擴充點已預留 |

### 擴充點說明（如何新增未來功能）
1. 實作 `travian.sim.subsystems.SimSubsystem`（覆寫 `name` 與 `tick(world, dt_s)`）。
2. 透過 `world.register_subsystem(my_sub)` 註冊至 `TravianSimWorld`。
3. 在 `SimGamePage` 新增對應讀寫方法並於 `WriteGateway` 加上角色權限與讀回驗證。

---

## 2. 停火後正式重新上線 Runbook

### 2.1 上線前環境變數（systemd drop-in / env）
```bash
TRAVIAN_V2_LIVE=1
TRAVIAN_V2_MODE=same_unit
TRAVIAN_V2_CEASEFIRE_RECOVERY=1
TRAVIAN_V2_CEASEFIRE_MAX_CLEARING=40
TRAVIAN_V2_OASIS_CUTOVER_LEDGER=data/v2_oasis_cutover_ledger.json
TRAVIAN_V2_OASIS_CUTOVER_BATCH=10
TRAVIAN_V2_OASIS_CUTOVER_BUDGET_S=90
TRAVIAN_V2_CYCLE_BUDGET_S=420
TRAVIAN_V2_MAX_CLEARING_PER_CYCLE=12
```

### 2.2 啟動順序（待 Peter 宣布停火結束後執行）
1. **確認目前服務仍為停止**：`systemctl is-active travian-automation.service` → `inactive`。
2. **拉取最新 `feat/dead-farm-auto` commit**，並備份目前的 `data/v2_oasis_cutover_ledger.json`（目前狀態 `started`、已驗證 56 列，新版會自動跳過這 56 列並分批接續剩餘列）。
3. **啟動服務**：`sudo systemctl start travian-automation.service`。
   - `v2-sender` 會自動等待 `v2_recovery_ready` 事件，**在停火恢復清兵完成前絕不按 Start all**。
   - `v2_orchestrator` 第一輪會先執行 `run_ceasefire_recovery`（清除過期預留、對啟用中綠洲派最壞情況清兵或先停用排隊）、釋放 `v2_recovery_ready`、執行 `run_cycle()`（立即處理 9 張混合清單與 `#2237` 預算超支）、最後跑 1 批 10 列 `oasis_cutover`。
4. **重新啟用每小時巡檢**（停火時曾暫停）。

### 2.3 上線後 2 週期驗收檢查項目
- [ ] Log 出現 `[v2-orch] ceasefire_recovery cleared=... deactivated=...` 且之後才出現 `[v2-sender] start_all #1`。
- [ ] 連續 2 輪 `[v2-sender] start_all` 皆 `ok=True`、`refused=0`（包含 `#2237`）。
- [ ] `v2_actions.jsonl` 中 `00-1C (11607)` 寫入數 = `0`、`result="refused"` = `0`。
- [ ] 遊戲內實讀：混合清單數遞減至 `0`、無任何 `attack<60` 兵種只派 1 隻、所有啟用羊單 `onlyLosses=True`。
- [ ] `v2_oasis_cutover_ledger.json` `status` 順利從 `started` → `in_progress` → `completed`，每輪耗時 < 90 秒，不阻塞 `run_cycle()`。

### 2.4 回滾條件與指令
若出現以下任一情況，立即停止服務並回滾：
- 連續 2 輪 `Start all` 失敗或啟用中綠洲列未派出。
- `00-1C (11607)` 出現任何寫入或派兵，或出現 `attack<60` 單隻派兵。
- 未清兵綠洲被開啟造成大規模 `111`／`11` 紅劍陣亡。
- 回滾目標：`7eac854`（上次通過兩週期之 v2）或 `d129cbe`（v1 舊版，並移除 `TRAVIAN_V2_LIVE`）。
