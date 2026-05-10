# asset_relay — 接力式 ERC20 歸集工具

當被盜錢包持有的 ERC20 **不支援 EIP-3009 / EIP-2612 permit**、無法走離線預簽名歸集時，本工具用「安全錢包 A 來回接力」的方式逐一搬走 token：

```
安全錢包 A ──少量 native gas──▶ 被盜錢包 #N
被盜錢包 #N ──全部 token──▶ 安全錢包 A
被盜錢包 #N ──剩餘 native (扣 21000 * gasPrice)──▶ 安全錢包 A
                          (回到安全錢包 A，換下一支被盜錢包)
```

每支錢包獨立完成才處理下一支 — 安全錢包 A 在所有被盜錢包之間**接力 (relay)**，避免一次性把 gas 預付給所有錢包導致被攻擊者一次掃光。

> **何時該用這支？** 只有當代幣**不支援** EIP-3009 / permit 時才用 `asset_relay`。  
> 若代幣支援 EIP-3009 (`transferWithAuthorization`) 或 EIP-2612 (`permit`)，請改用 [asset_rescue](https://github.com/0xoshinoaj/asset_rescue) — 那是離線預簽名流程，沒有被攻擊者搶跑的問題。

---

## 專案結構

```
.
├── config.toml                # 主要設定 (token、gas、執行參數、選用的 chain)
├── .env                       # 安全錢包私鑰 (請依 .env.example 建立)
├── compromised_keys.txt       # 被盜錢包私鑰清單 (依範例建立)
├── asset_relay.py             # 入口
├── test_rpc.py                # 測試 utils/rpc.toml 內所有 RPC 連線
├── requirements.txt
└── utils/
    ├── chain.py               # 交易組裝 / gas 估算 / 收單
    ├── config.py              # 設定載入與驗證
    ├── console.py             # 顏色輸出
    ├── rpc_profiles.py        # 共用 RPC profile loader (POA middleware、健康檢查)
    └── rpc.toml               # 多鏈 RPC 清單 (跟 utils/ 一起搬就能帶到別的專案)
```

`compromised_keys.txt` 與 `.env` 已加入 `.gitignore`，不會被 commit。

---

## 安裝

需要 Python 3.10+。

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 設定步驟

1. **`.env`**

   ```bash
   cp .env.example .env
   ```

   填入 `SAFE_WALLET_PRIVATE_KEY=0x...`。

2. **`compromised_keys.txt`**

   ```bash
   cp compromised_keys.txt.example compromised_keys.txt
   ```

   每行貼一支被盜錢包私鑰，順序就是歸集順序。

3. **`config.toml`**

   - `[network].chain`：對應 `utils/rpc.toml` 中 `[chains.<key>]` 的 key（例如 `bsc_mainnet`、`eth_mainnet`、`base_mainnet`）。
   - `[token].address`：要歸集的 ERC20 token 合約地址。
   - `[gas]`：依鏈調整 gas limit / multiplier。EIP-1559 鏈保留 `use_eip1559 = true`，老鏈會自動 fallback 成 legacy。
   - `[execution]`：每步驟之間延遲、最小 token 視為 0 的下限、RPC 健康檢查逾時。
   - `[runtime].dry_run`：**第一次跑請保持 `true`**，會印出計畫但不送交易。

4. **`utils/rpc.toml`**

   多鏈 RPC 清單，每個 `[chains.<key>]` 含 `urls`（候選清單，依序試連）、`chain_id`、`native_symbol`、`poa`、`explorer_tx_url`。可自行新增鏈段落，再回到 `config.toml` 修改 `[network].chain`。

   先用 `python test_rpc.py` 確認你目前環境能連到的節點，再執行歸集。`build_web3` 啟動時會 `pick_first_healthy_rpc`，自動跳過掛掉的節點。

---

## 執行

```bash
# 1. dry-run 預演 (不送交易，只印計畫)
python asset_relay.py

# 2. 確認沒問題，將 config.toml [runtime].dry_run 改為 false 後再次執行
python asset_relay.py
```

執行流程裡會用三色輸出：

- 綠色：成功 / 區段標題
- 黃色：警告 / 跳過 / dry-run 提示
- 紅色：失敗 / 錯誤

每支錢包會印出餘額、預估 gas、實際送出的交易 hash 與 explorer 連結。

---

## 安全建議與注意事項

1. **務必先 dry-run**：第一輪建議 `dry_run = true`，確認金額、gas 估算、餘額都對。
2. **funding 多送一點**：`funding_gas_multiplier` 預設 1.4。基準是 `erc20_gas_limit * effective_gas_price`，多送一點可避免 gas price 跳動造成 token transfer 卡住。
3. **dust 回收要留一點**：若擔心被搶跑或 gas 突漲，把 `dust_safety_buffer_wei` 設大一點，犧牲少量 dust 換穩定。
4. **被監控錢包**：funding tx 一上鏈，攻擊者的 sweeper bot 可能會跟著掃。為了縮短窗口期：
   - 將 `step_delay_seconds` 設小（但不要 0，避免 nonce 同步問題）。
   - 用較高 `gas_price_multiplier`（例如 1.3+）讓 token transfer 優先打包。
   - 若鏈支援私有 mempool（Flashbots Protect、bloXroute、MEV Blocker 等），可改用該 RPC。
5. **私鑰安全**：`.env` 與 `compromised_keys.txt` 都不要 commit、不要丟到雲端、不要貼到聊天室。
6. **失敗繼續**：`continue_on_error = true` 會跳過失敗錢包繼續下一個；想中斷就改 `false`。

---

## 常見問題

**Q: 送了 funding 後 token transfer 失敗，怎麼辦？**

重新跑 `asset_relay.py` 即可。腳本會先比對既有 native 是否已足夠：若夠就不會再 fund，直接送 token transfer，因此重跑不會額外多花 gas。

**Q: 為什麼 token 餘額為 0 仍會嘗試處理？**

預設不會（`min_token_amount = 1` 以下會被視為 0 並跳過）。若想連 dust native 也回收，把 `sweep_dust_when_no_token` 設為 `true`。

**Q: 想換鏈？**

修改 `config.toml [network].chain`，並確認 `utils/rpc.toml` 內有對應的 `[chains.xxx]`，token 合約地址也要改成該鏈的版本。

**Q: RPC 全掛了 / 想換 RPC？**

直接編輯 `utils/rpc.toml`，把可用節點放到對應 `[chains.xxx]` 的 `urls` 陣列前面（最上面就是優先順序最高）。也可以先 `python test_rpc.py` 看哪幾條目前活著。

---

## 流程示意（per 被盜錢包）

```
┌──────────┐            ┌───────────────┐            ┌──────────┐
│ Safe A   │            │ Compromised i │            │ Safe A   │
└────┬─────┘            └───────┬───────┘            └─────▲────┘
     │ 1) fund native gas       │                          │
     │ ───────────────────────► │                          │
     │                          │ 2) ERC20.transfer (all)  │
     │                          │ ────────────────────────►│
     │                          │ 3) confirm balance == 0  │
     │                          │ 4) refund leftover native│
     │                          │ ────────────────────────►│
                              ── 換下一支 Compromised i+1 ──
```
