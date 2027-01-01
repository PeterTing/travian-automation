# v2 離線模擬環境覆蓋率與上線手冊

最後更新：2027-01-01（台北時間 UTC+8）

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
| 羊單效率與兵力配置（含 111/11、`attack<84.5>=2`、整張清單關閉） | `travian/automations/farm_list.py`、`farm_trim.py`、`travian/v2/list_organizer.py` | `TravianSimWorld` + `SimGamePage` + `scenarios.py` | `tests/test_v2_list_organizer.py`、`test_sim_full_coverage.py` | 完整 12–36 週期端到端驗證 |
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
- **原因**：`same_unit` 依歷史小波次或缺失 `raid_stats` 將大量死羊列縮到 `1–5` 隻，導致單波負重過低、吃不下停火累積與穩態產量；`baseline` 保留原有效兵力、嚴守 `attack<84.5>=2` 與綠洲 `111/11`，並依效率把 `#2237` 的 5 列超遠低效列整張關閉於 `v2-dead-e0-5-tail`。
- **結論**：**正式上線建議先採用 `baseline` 模式**，待 `report_collector` 滿包率回饋機制完善後再評估動態縮放模式。（此為舊版建議；現行決定見第 6 節：開戰維持 `same_unit`。）


## 4. 綠洲真實重生機制（依「Oasis farming from a nerd」取代 1.6 隻/hr 假設）

- **固定重生順序與精確秒數**：`rat 5:00` → `spider 6:00` → `snake 7:00` → `bat 8:00` → `boar 9:00` → `wolf 10:00` → `bear 11:00` → `croc 12:00` → `tiger 13:00` → `elephant 14:00`。前一種全生完才換下一種，不會跳順序。
- **計畫＋冷卻＋被搶觸發＋停火同步**：觸發時預先決定該輪動物清單，全生完後進入數小時至數天隨機冷卻（冷卻期間不重生）；冷卻結束後每次被搶有機率觸發下一輪。停火／改版／開服時全地圖綠洲同步重生與同步停生。
- **VM `oasis_cache.sqlite3` 交叉驗證（111 個非空綠洲）**：
  - `clay/clay_crop`：`spider, rat, boar`（異常 1/12 = 8.3%，`bear`）
  - `wood/wood_crop`：`boar, wolf, bear`（異常 2/30 = 6.7%，`tiger, bat`）
  - `iron/iron_crop`：`rat, spider, bat`（異常 3/38 = 7.9%，`snake, elephant`）
  - `crop/crop50`：全物種、`croc/tiger/bear/elephant` 居多（0 異常）
  - 非純糧綠洲總異常率 **6/80 = 7.5%**，完全符合資料表描述。
- **613 秒（10:13）派兵間隔下 `111/11` 最壞組合存活表**：
  - `07-1C`（高盧 `t4=1, t6=1`，鐵匠 20）：鐵／黏土／木 **0 損安全**；純糧遇 `{bear:1,croc:1}`、`{croc:1,tiger:1}`、`{tiger:1,elephant:1}`、`{elephant:1}` 會全滅。
  - `08-3C / 09-3C`（匈奴 `t4=1, t5=1, t6=1`，鐵匠 20）：鐵／黏土／木 **0 損安全**；純糧僅遇 `{tiger:1,elephant:1}` 與 `{elephant:1}` 會全滅（單隻 `croc` / `tiger` 可 0 損擊殺）。
  - `11-Teuton-2C`（日耳曼 `t1=2, t6=1`，鐵匠 20）：`t1` 攻擊較低，遇 `{bat:3}`（鐵）、`{boar:3}`（黏土）、`{boar:3}/{wolf:3}/{wolf:1,bear:1}/{bear:1}`（木）及純糧 12 種組合會損 1 隻 `t1`（`t6` 存活清光，觸發黃劍）。
- **停火純讀取取樣器限制**：冷卻期間或無人搶奪時綠洲本來就不會重生，因此停火期間每 30 分鐘取樣主要用於量測「停火現況與冷卻狀態」，無法單獨作為重生速度擬合依據。

## 5. `same_unit` vs `baseline` 語意與 36 週期上線決策

- **`baseline`**：保留既有 v1 各列兵種與數量（僅強制 `attack<84.5>=2` 與綠洲 `111/11`），依效率排序並整張關閉低效清單。缺點是會沿用 v1 過時的大波次（即 20:04 造成 73 列被拒的根因），**不建議作為上線預設**。
- **`same_unit`（推薦上線）**：不換兵種，依 `raid_stats`（含連滿包 `consecutive_full_bags >= 2` 時自動依 `last_capacity * 1.6` 上調）與偵查資源動態計算每列兵數，受限於總兵力扣除清兵保留與來回波數，兵力不足時從效率最低的整張清單關閉。
- **修正後 36 週期（6.6h）模擬結果**：`same_unit` 死羊收益自 5,675 提升至 **67,822.0 res/hr**，且全 36 週期所有核心不變量皆為 **0 違規**（`max_mixed_lists=0`、`max_active_non_canonical_oasis=0`、`final_non_canonical_oasis=0`、`cutover_completed=True`）。

## 6. 現行預設（Peter 2027-01-01 決定）

- **死羊觀察期**：預設觀察滿 6 小時且至少 6 次非滿包即畢業；未達條件者繼續觀察至滿 24 小時。綠洲不進入觀察期。
- **兵種模式**：開戰時維持 `TRAVIAN_V2_MODE=same_unit`。未設定環境變數時同樣使用 `same_unit`。
- **map.sql**：每天在預估更新時間後 5 分鐘檢查一次，初始預估為 08:00（台北時間 UTC+8），即 08:05 首次檢查。優先使用 HEAD；`Last-Modified` 或 ETag 未變就不下載。此伺服器在 2027-01-01 的實測回應沒有 `Last-Modified` 或 ETag，此時每天的檢查會下載一次並以 SHA-256 比對內容。尚未更新時每 30 分鐘重試一次，最多重試 3 次（每天最多 4 次檢查）；仍未更新則等到隔天。抓到更新後，將時間記錄在 `data/dead_farms.sqlite3.map_schedule.json`，用來校正隔天的預估。沒有伺服器時間時，記錄的是首次發現更新的時間。

## 7. 開戰後單列換兵種實測

此流程只在開戰後、經 Peter 同意且服務已正常運作時執行。工具預設為預覽；只有加上 `--execute` 才會經 `WriteGateway` 寫入。工具不會自行按 Start all。

1. **挑一列**：維持 `TRAVIAN_V2_MODE=same_unit`。選一個已開啟搶劫模式的村莊（不可為 00-1C），挑一列已開啟的死羊：近期為綠劍、距離近、新兵種在家兵力充足，且下次 Start all 時可送出。不可選綠洲、待偵查或觀察清單、ASI、同聯盟，或已被其他玩家佔領的目標（Natars 例外）。新數量須符合 `attack<84.5` 至少 2 隻，且不超過扣除其他已開啟列及清兵保留後的實際在家兵力。該清單須為 `onlyLosses=True`。

2. **避免與自動流程同時寫入**：等一次正常的 Start all 完成後停止服務，並盡快完成下列操作及重新啟動，不要錯過下一個每 11 分鐘的 Start all。
   ```bash
   sudo systemctl stop travian-automation.service
   cd /home/box/travian-automation
   ```
   以下函式使用服務原本的環境設定檔，不會印出其中內容：
   ```bash
   uc() {
     sudo systemd-run --wait --pipe --collect --uid=box --gid=box \
       --property=WorkingDirectory=/home/box/travian-automation \
       --property=EnvironmentFile=/home/box/travian-automation/.env \
       /home/box/travian-automation/.venv/bin/python -m travian.v2.unit_conversion "$@"
   }
   ```

3. **預覽單列**：將下列範例值換成實際村莊、清單、座標、兵種與數量。預覽不會修改遊戲。
   ```bash
   uc convert --record data/unit-conversion-test.json \
     --village-id 17314 --list-name v2-dead --xy '10|20' --unit t6 --count 2
   ```

4. **執行換兵種並讀回**：使用與預覽完全相同的參數，加上 `--execute`。工具先把原始兵種、數量存入紀錄檔，再以 `ListOrganizer` 角色呼叫 `WriteGateway.edit_slot_troops`，最後重新讀取遊戲中的羊單。
   ```bash
   uc convert --record data/unit-conversion-test.json \
     --village-id 17314 --list-name v2-dead --xy '10|20' --unit t6 --count 2 --execute
   ```
   確認 `status` 為 `converted`、`readback` 只有指定的新兵種與數量，原本所有舊兵種均為 0，且該列仍開啟。也可在遊戲中重新開啟該列的 Edit 視窗確認。任何拒絕、讀回不符或未完成，都不得切換全域模式，直接執行下方回退。

5. **重新啟動並等待正常 Start all**：
   ```bash
   sudo systemctl start travian-automation.service
   ```
   等待下一個正常排程的 Start all（每 11 分鐘），不要額外手動連按。從 `data/v2_actions.jsonl` 的 Sender `press_start_all` 紀錄，確認該清單、該列確實送出。若兵力仍在途中，等待後續正常週期，不要把未送出當成通過。

6. **驗證送出結果**：等該波抵達並收錄戰報，或確認 `data/troop_ledger.sqlite3` 已記錄該次派兵後，再次於一次 Start all 完成後短暫停止服務，執行：
   ```bash
   sudo systemctl stop travian-automation.service
   uc verify --record data/unit-conversion-test.json
   ```
   必須同時滿足：重新讀回舊兵欄已清空、只剩新兵種、該列開啟、轉換後的正常 Start all 有送出該列，而且派兵紀錄或戰報顯示送出的兵種與轉換時一致。結束碼 0 且 `ok: true` 才算通過。若只差戰報或派兵證據，重新啟動服務並繼續維持 `same_unit`，稍後再驗證。

7. **全部通過後才切換**：仍在服務停止狀態下，先保存全部死羊列的現況，供全面切換後回退。此快照會保留剛才單列測試之前的原始兵種。
   ```bash
   uc snapshot --record data/unit-conversion-before-all.json \
     --single-record data/unit-conversion-test.json
   ```
   編輯 `/home/box/travian-automation/.env`，只將 `TRAVIAN_V2_MODE` 改為（或新增為） `unit_aware`；若 systemd drop-in 也設定了此變數，須一併確認。然後啟動：
   ```bash
   sudo systemctl start travian-automation.service
   ```
   觀察接下來至少兩個正常週期，確認沒有被拒次數異常增加、綠洲仍為固定編制，且清單沒有混合開關或混合綠洲與死羊。

### 回退方式

1. 停止服務：`sudo systemctl stop travian-automation.service`。
2. 編輯 `/home/box/travian-automation/.env`，設為 `TRAVIAN_V2_MODE=same_unit`。移除或修正會覆蓋此值的 systemd 設定；若修改了 systemd drop-in，執行 `sudo systemctl daemon-reload`。只改回模式不會自動還原已換過兵種的列，因為 `same_unit` 會沿用該列目前的兵種。
3. 單列測試失敗時，預覽並還原該列：
   ```bash
   uc rollback --record data/unit-conversion-test.json
   uc rollback --record data/unit-conversion-test.json --execute
   ```
   若已全面切換成 `unit_aware`，改用全面切換前的快照，還原所有兵種已改變的死羊列：
   ```bash
   uc rollback --record data/unit-conversion-before-all.json
   uc rollback --record data/unit-conversion-before-all.json --execute
   ```
4. 回退仍經 `WriteGateway` 並讀回驗證，且遵守相同的安全規則。若原兵種尚未回家、數量不足、目標已被佔領或其他原因導致失敗，保持服務停止並逐列檢查輸出；兵力返回後可重跑同一回退指令。已變為不可攻擊的目標不要恢復攻擊，維持關閉或不轉換。
5. 確認讀回結果後啟動服務；若當時尚未準備恢復運作，保持 inactive：
   ```bash
   sudo systemctl start travian-automation.service
   ```
   已在途中的兵力無法用此工具撤回，待其自然返回。再次實測另一列時，使用新的 `--record` 檔名，保留舊紀錄。
