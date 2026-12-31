# travian-automation v2 定案規格書（Steps 1–6）

> **分支**：`rewrite/v2`（基於 `feat/dead-farm-auto` `d129cbe`）  
> **更新時間**：2026-12-31 12:15 Asia/Taipei (CST, UTC+8)  
> **狀態**：已完成 Peter 拍板決議（12:03 / 12:07 / 12:08）、沙盤疑點實證修正、全 6 種族 Edit Dialog 唯讀驗證，並實作 Step 1 `travian/v2/list_organizer.py`（離線實路徑測試通過）。**現行 production（`d129cbe`）完全未動。**

---

## 1. 定案核心原則與 Peter 拍板決議（2026-12-31）

1. **觀察效率羊單（`觀察效率羊單`，Step 6）**：**僅限死羊**，固定觀察 **24 小時** 後分類進對應效率區間羊單。**綠洲不進觀察**，發完清兵波後直接加入對應綠洲清單，立即啟用並首發 1 次。
2. **真人死羊紅／黃劍連坐規則（Step 4）**：真人死羊發生紅／黃劍時，**該玩家名下所有其他村莊（跨所有 7 個啟用搶劫村）一併移入 `死羊復活`**（停用）。**Natars 排除**（Natars 永遠視為死羊，交偵查＋拆遷）。
3. **`城內有兵力`（4 桶）與 `死羊復活` 定期重檢**：固定冷卻 **4 天**；滿 4 天後若 `map.sql` 顯示該玩家再度不活躍，重回 `待偵測` 重新偵查。
4. **磚／鐵綠洲歸類規則**：凡含黏土（磚）或鐵之綠洲（`clay`、`clay_crop`、`iron`、`iron_crop`、`brick_iron`）一律歸為 **磚／鐵綠洲**；其餘（`wood`、`wood_crop`、`crop`、`crop50`）歸為 **其他綠洲**。
5. **羊單大小與效率區間分級（無人工列數上限）**：
   - 唯一硬上限為遊戲本身 **每張清單 100 列**（超過自動溢出編號 `-2`、`-3`）。
   - 死羊依 **效率區間（Efficiency Band）** 分清單，清單名稱直接帶區間（`v2-dead-e50+`、`v2-dead-e20-50`、`v2-dead-e5-20`、`v2-dead-e0-5`）。
   - 兵力不足時，**只切分最低可開區間，僅關閉其尾端（`-tail`）**，兼顧開關粒度與「單張清單絕不混放啟用／停用列」鐵律。
   - 綠洲維持空間鄰近分群（預設目標 ≤35 列/張、硬上限 100 列/張），且開／關分開置放。
6. **`Sender` 與暫存／隔離清單不變量（12:03 + 12:07）**：
   - **移除 `standby_active` 閘門**。`Sender` 獨立專用瀏覽器通道，**永遠只按 `Start all`**，絕不委派、不改兵、不關列，且不被其他任務阻塞。
   - 透過單一原子搬移閘門（先停用 → 搬移 → 以 `(x,y)` 讀回確認停用），**設計上暫存／隔離清單絕不應出現啟用列**。
   - 若因遊戲 UI 例外仍出現啟用列：**該清單的唯一 Owner 於該輪 `Start all` 送出後同週期立即將其停用**，同時 Patrol 報錯（`Sender` 仍只管按 `Start all`）。
7. **常駐鐵律（WriteGateway 單一寫入閘門強制驗證）**：
   - `00-1C (11607)` 停用不搶。
   - **絕不搶 ASI（`alliance_id=19`）**；**絕不拆 KOALA**；死羊被真人（含 KOALA）佔領即移除，唯獨 Natars 保留。
   - **`attack < 60` 兵種每列至少 2 隻**，絕不為 1。
   - 死羊與綠洲絕不混單；遊戲畫面順序 **綠洲清單必在死羊清單上方**。

---

## 2. 5 個互不重疊的角色與寫入權責矩陣

| 角色（Role） | 負責步驟 | 唯一寫入權限（其他角色禁止寫入） |
|---|---|---|
| **1. `ListOrganizer`** | Step 1 + Step 2 + Step 6（24h 觀察） | 啟用羊單（`v2-oasis-brick-iron-*`、`v2-oasis-other-*`、`v2-dead-<band>`、`觀察效率羊單`）之分級、調兵、開／關；綠洲清兵後立即啟用首發；將紅／黃劍移入隔離清單（原子先停用＋讀回確認） |
| **2. `Sender`** | Step 3 | 唯一每 11 分鐘按 `Start all`（專用瀏覽器通道，無 `standby_active` 閘門） |
| **3. `QuarantineHandler`** | Step 4 | 唯一處置 `v2-red-sword` / `v2-yellow-sword`（綠洲交回 `ListOrganizer`；Natars 交偵查＋拆遷；真人含跨村同玩家全村移入 `死羊復活`）；同週期清理其名下意外啟用列 |
| **4. `DiscoveryScouter`** | Step 5 | 唯一比對 `map.sql` 寫入 `待偵測`、由偵查村派 1 資源＋1 防禦雙波（含持久化 `in_flight` 與 24h `rescout_cooldown`）、分流至 `偵查失敗` 或 4 個 `城內有兵力` 清單（停用＋`t9=22`）、4 天重檢；同週期清理其名下意外啟用列 |
| **5. `Demolisher`** | Step 4（Natars）+ Step 5/6 | 唯一對確認 `has_def==0`、非 KOALA/ASI、非首都皇宮目標派衝車／投石車拆除城牆與行宮；拆完交給 `ListOrganizer` 進 `觀察效率羊單` |

---

## 3. 目標端到端生命週期狀態機（單一 Owner 轉換）

```
[map.sql 新候選]
   └─(DiscoveryScouter)─▶ [待偵測 (inactive)]
                              ├─ 偵查死亡 ─(DiscoveryScouter)─▶ [偵查失敗 (inactive)]
                              ├─ has_def > 0 ─(DiscoveryScouter)─▶ [城內有兵力×4 桶 (inactive, t9=22)]
                              │                                       └─ 滿 4 天且 map.sql 再度不活躍 ─(DiscoveryScouter)─▶ [待偵測]
                              ├─ has_def == 0 & (wall>0 or res/pal>0) & 非KOALA & 非首都皇宮
                              │    └─(Demolisher)─▶ [待拆除] ─(拆完歸0)─▶ [觀察效率羊單]
                              └─ has_def == 0 & 無牆無行宮 & max_res > cranny
                                   └─(ListOrganizer)─▶ [觀察效率羊單 (固定觀察 24h, 動態調兵)]
                                                          └─ 滿 24h ─(ListOrganizer)─▶ [v2-dead-<band> (依效率區間啟用/尾端停用)]
                                                                                          ├─(Sender)─▶ 每 11 分鐘 Start all
                                                                                          └─ 紅/黃劍 ─(ListOrganizer 原子停用搬移)─▶ [隔離清單]
                                                                                                ├─ 綠洲 ─(QuarantineHandler → ListOrganizer)─▶ 清兵波→回綠洲單→立即啟用首發
                                                                                                ├─ Natars ─(QuarantineHandler → DiscoveryScouter/Demolisher)─▶ 偵查→拆牆/行宮→觀察效率羊單
                                                                                                └─ 真人 ─(QuarantineHandler)─▶ [死羊復活 (inactive, 含跨村同玩家全村)]
                                                                                                                                  └─ 滿 4 天且再度不活躍 ─(DiscoveryScouter)─▶ [待偵測]
```

---

## 4. 沙盤疑點實證修正與保守估計（2026-12-31 11:49 CST 線上快照）

### 4.1 疑點 B1：為何舊版 Variant D 出現 755k res/hr（5.6x 高估）？
舊沙盤存在三個疊加高估 Bug：
1. **存量當流量（Stock vs Flow）**：將偵查報告倉庫存量 `lootable * 0.25` 當作每 11 分鐘可重複掠奪（例如 `-122|-148` 存量 214,026 被算成 291,854 res/hr，但 48h 實績 `n=92, avg_haul=2,834` 僅 ~5,432 res/hr）。23 列因此虛增 618k res/hr。
2. **單次滿袋外推**：`full_bag → booty_max * 1.8` 把單次久未搶的 16,000 大包（`72|120` 48h `n=34` 僅 0.7 次/時）乘以 5.45 次/時，虛增為 157,091 res/hr。
3. **忽略 48h 實際發送頻率**：`raid_stats` 48h 真實資源流量為 `sum(n * avg_haul / 48h) = 108,004 res/hr`（177 列有紀錄），加上 120 列無紀錄之保守先驗，真實可持續死羊上限約 **136k–185k res/hr**。

**修正後實證結果（直接執行 `travian.v2.ListOrganizer`）**：

| 模式 | 保守預估總產出（res/hr） | 死羊（res/hr） | 綠洲（res/hr） | 開啟綠洲 | 開啟死羊 | 穩態兵力利用率 |
|---|---:|---:|---:|---:|---:|---:|
| `baseline`（維持現有兵數） | 140,172 | 76,246 | 63,926 | 435 / 473 | 144 / 297 | 50.7% |
| `same_unit`（不換兵種，只調兵數＋分區間＋尾端切分） | **248,616** | 185,015 | 63,600 | 433 / 473 | 294 / 297 | 31.3% |
| `unit_aware`（主力兵種優化＋分區間＋尾端切分） | **247,710** | 183,784 | 63,926 | 435 / 473 | 297 / 297 | **18.2%** |

> **關鍵發現**：修正高估後，`same_unit`（248.6k，1.77x 基線）與 `unit_aware`（247.7k，1.77x 基線）產出幾乎相同，但 `unit_aware` 兵力利用率僅 **18.2%**（省近半穩態兵力）。兩種模式皆保留可切換，Stage 3 將在 `v2-test` 驗證 UI 換兵種寫入是否穩定再決定預設模式。

### 4.2 疑點 B2：為何舊版統計出現 258 個「0 防守兵力待拆」目標？
- **130 個為重複計數 Bug**：舊 `count_step5_buckets` 漏寫 `elif`，把已在現有羊單上的 130 個目標重複計入。
- **其餘 128 個非在單目標**：`scout_failed_inactive` 75（含 `player_troop_lockout` 31、`zero_haul_cranny` 36、`raid_yellow_sword` 4）、`excluded (target_missing)` 28、`paused_unprofitable` 17、`KOALA` 25、`lootable<=0` 91。
- **修正後互斥統計**：真正可立即拆除（`scouted_ready`、非 KOALA/ASI、`lootable>0`）僅 **3 個**（`-34|140`、`-77|62`、`-36|136`，皆為 Natars）；其餘 **124 個**已透明歸入 `demolish_stale_or_excluded`。

### 4.3 疑點 B3：為何 `02 (18268)` 利用率僅 5.6% 卻關閉 `dead-t2`，且 `21-2C (7739)` 為 0 res/hr？
- **`02 (18268)`（高盧）**：舊版用 `min(home, 2000)` 選主力兵種，誤把當時在家的防騎 `t5`（`total=3,991, attack=45<60 → floor=2`）排在主力快騎 `t4`（`total=13,121, home=627, attack=90 → floor=1`）之前，導致 52 個平均 176 格遠目標卡死 `t5`。**修正為依 `total` 穩態運力並優先 `attack>=60` 搶劫兵種後，`02` 改選 `t4`，52/52 列全開，預估 45,334 res/hr（利用率 10.5%）**。
- **`21-2C (7739)`（斯巴達）**：總兵力僅 `t4=434, t6=399`，19 列平均 44.2 波在途（合計需 840 穩態兵力），舊版全塞進 1 張整開整關清單導致 0 res/hr。**導入 Decision #5 效率區間＋尾端切分與 `t4` 溢出後，`21-2C` 全部 19 列開啟，預估 4,542 res/hr（利用率 74.0%）**。

### 4.4 全 6 種族 Farm-List Edit Dialog 唯讀實測（Task C）
2026-12-31 12:13 CST 於線上遊戲唯讀開啟（嚴格只讀 DOM 並 Cancel 關閉，**零 Save、零修改**）：
- **Roman (`16572/#1749`)、Teuton (`18256/#1931`)、Gaul (`18268/#1181`)、Egyptian (`11607/#14`)、Hun (`17314/#483`)、Spartan (`7739/#2282`)** 全數 6 種族之 Edit Dialog 皆完整渲染 **`t1`–`t10` 共 10 個 `input.unitAmount`**，且 **`t9`（執政官／族長）與 `t10`（拓荒者）均為 `visible=true, disabled=false, readOnly=false`**。
- 實際送出 `t9=22` 與換兵種（`t1→t4`、`t3→t5`）後端是否接受，將於 Stage 3 在可逆暫存清單 `v2-test` 實測驗證。

---

## 5. 12:03 Patrol 回歸驗收案例（必須全部解決）

1. **`Start all` 準時性（修復 11:45:07 → 12:01:10 間隔 16 分鐘）**：`Sender` 獨立專用瀏覽器通道，絕不被 `ListOrganizer`（原耗時 695s）或其他任務搶佔。
2. **杜絕每小時重複防禦偵查（修復 `160|-73`、`164|-80`、`-129|-160`）**：`DiscoveryScouter` 單一 Owner，持久化 `in_flight` 與 24h `rescout_cooldown`。
3. **UI 換兵種 `readback_mismatch`（修復 `#708 t1→t4`、`#1743 t3→t5`）**：Stage 3 先在 `v2-test` 實測換兵種寫入與讀回；若遊戲 UI 不支援直接換兵種，預設啟用 `same_unit` 模式（248.6k res/hr）。
4. **零混合清單／零拆完卡關／零暫存誤啟用（修復 `#2168`、`#2236`、`#2265 82|-67`）**：每張清單單一 `active` 狀態、拆完歸 0 自動進 `觀察效率羊單`、暫存清單由 Owner 同週期強制停用。
5. **綠洲清兵佇列上限與優先級（修復 ~78 筆積壓、最久 ~19h）**：依效率＋等待時間排序並限制每輪清兵配額，避免積壓。


### 5.1 13:18 Patrol 追加回歸驗收案例（必須全部納入 Stage 3/4 切換前驗收）

1. **觀察清單卡死（`21-2C #2265 82|-67` Natars）**：自 `12-28 15:54 CST` 起停用且 `fail_reason=observation_restart_ready`；v1 於 `13:04` `restore_add` 失敗且 `troop gateway write_failed list=2168 82|-67`。**注意：`v2 GamePort.add_slot` 目前仍為 `NotImplementedError`，切換前（Stage 3/4）必須補齊實作並通過讀回驗證測試。**
2. **每小時重複防禦偵查持續發生**：`164|-80`（08:47 / 09:50 / 11:03 / 12:05 / 13:07）、`-129|-160`（最新 13:07）、`160|-73`（最新 12:49）；v2 `DiscoveryScouter` 必須以持久化 `in_flight` + 24h `rescout_cooldown` 徹底消除。
3. **滿載未加兵（`02 #2241 -136|-31`）**：`12:08–12:28` 連續 3 次滿載仍停在 `t4=184`（規劃需 `t4=552`，`02` 在家 `t4=4630`）；v2 `ListOrganizer` 單一寫入必須依實際家兵上限與滿載訊號直接擴兵並讀回驗證。
4. **6 張可負擔卻關閉的清單（`#2278`、`#1787`、`#2056`、`#708`、`#2236` 等）**：其中 `#708` 與 `#2236` 發生換兵種讀回不符（`conversion readback mismatch`）；v2 須依單一效率尺開啟所有可負擔清單，並在 `same_unit` 模式或 Stage 3 驗證換兵種後確保零 `mismatch`。
5. **綠洲清兵佇列積壓（54 筆超過 1 小時，最久 ~20.5h：`1398:116:142` 自 `12-30 16:45 CST`）**：v2 依效率＋等待時間排序並設清兵配額與過期重驗，避免無限積壓。

---

## 6. 四階段測試與上線切換計畫（Peter 12:08 授權定案）

1. **Stage 1 — 離線實路徑測試（已完成 Step 1）**：以真實線上快照執行實際模組程式碼，`exit code == 0`。
2. **Stage 2 — 全 7 村 Shadow Mode（只讀不寫，≥6 連續週期／約 1h+）**：
   - v2 與 v1 併行於全部 7 個啟用村莊，v2 嚴格只讀、零寫入。
   - 每輪記錄 v2 預計動作並與 v1／遊戲現況比對，**實測 `ListOrganizer` 跨 7 村單輪耗時預算**（對比舊版 ~19 分鐘）與 **跨村交互**（共用偵查村配額、拆遷派村、跨村同玩家連坐 `死羊復活`）。
   - 過關條件：連續 ≥6 輪零規則違規、零同輪矛盾決策。
3. **Stage 3 — 暫存清單 `v2-test` UI 寫入驗證（可逆，零碰真實目標）**：
   - 僅在新建暫存清單 `v2-test`（放 1 列無害停用目標）實測：搬移、停用、以 `(x,y)` 讀回、改兵數、換兵種（`t1→t4` / `t3→t5`）、寫入 `t9=22`；測完立即刪除 `v2-test`。
4. **Stage 4 — 全村一次切換（Cutover）與即時回滾**：
   - 於一次成功的 `Start all` 後立即全村切換至 v2，全程盯看前 **2 個完整週期**。
   - **任一觸發條件成立即刻回滾至 `feat/dead-farm-auto` `d129cbe`**：
     - `Start all` 未按下
     - 任一啟用中綠洲列漏發
     - 暫存／隔離清單在 Owner 輪次結束後仍殘留啟用列
     - 任一寫入被拒絕或讀回不符
     - 任一 ASI 或 KOALA 違規


---

## 7. 結構化動作日誌與跨輪次狀態驗證（Peter 12:22 硬性要求）

- **Append-only 結構化日誌（`travian/v2/action_log.py`）**：同時支援 JSONL 與 SQLite `v2_actions` 資料表，每筆紀錄包含：`ts_taipei`（`Asia/Taipei` `+08:00`）、`cycle_id`、`role`、`action`、`list_name`、`slot_id`、`xy`、`intent`、`reason`、`params_before` → `params_after`、`result`（`ok`／`failed`／`mismatch`／`refused`）、`readback` 證據、`duration_ms`、`error`。
- **WriteGateway 雙階段紀錄**：每次寫入前先寫 `intent`，讀回驗證後寫 `outcome`；**任何讀回不符（`mismatch`）一律計為失敗，絕不計為成功**。
- **非寫入／關鍵事件完整記錄**：`Start all`（含各清單 `sent / refused` 計數）、偵查派出（含 `arrival_eta_taipei`）、拆遷波（含 `rams / catas / target_building`）、以及 `V2Orchestrator` 規劃決策與輸入參數。
- **跨輪次驗證器（`ActionVerifier`）**：於下一輪讀取遊戲狀態時，逐筆比對上一輪宣稱 `ok` 的動作是否仍然成立，若遊戲狀態漂移或回彈即標記 `VerificationDrift`。
- **CLI 週期摘要報表**：`python -m travian.v2.action_log <actions.jsonl> [cycle_id]` 依週期與動作類型彙整 `ok / failed / mismatch / refused` 計數與失敗明細，供 Stage 2／Stage 3 監控與 Patrol 溯源。
