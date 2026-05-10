"""asset_relay — 接力式 ERC20 歸集主流程。

適用於不支援 EIP-3009 / EIP-2612 permit、只能走基本 transfer 的 ERC20。
需要 3009 / permit 路線請改用 asset_rescue (https://github.com/0xoshinoaj/asset_rescue)。

流程 (per 被盜錢包)：
    1. 檢查 token 餘額；若 < min_token_amount 則跳過 (或視設定收回剩餘 native gas)。
    2. 由安全錢包 A 送少量 native gas 給目標錢包，金額 ≈ erc20_gas_limit *
       max_fee * funding_gas_multiplier。
    3. 目標錢包把全部 token 轉回安全錢包 A。
    4. 確認 token 餘額為 0 後，將剩餘 native gas (扣除 21000 * gasPrice) 轉回
       安全錢包 A，盡量不留 dust。

每支錢包獨立完成才處理下一支 — 安全錢包 A 在所有目標之間來回接力 (relay)，
避免一次性把 gas 預付給所有錢包導致被攻擊者一次掃光。

執行前請務必先以 dry_run = true 驗證一輪。
"""

from __future__ import annotations

import sys
import time
import traceback
from dataclasses import dataclass
from typing import List

from eth_account.signers.local import LocalAccount
from web3 import Web3

from utils.chain import (
    GasFee,
    build_native_transfer,
    build_token_transfer,
    build_web3,
    explorer_link,
    fetch_gas_fee,
    format_token,
    get_token_contract,
    get_token_meta,
    load_account,
    send_signed,
)
from utils.config import AppConfig, load_config
from utils.console import (
    color_text,
    COLOR_GREEN,
    COLOR_YELLOW,
    print_error,
    print_success,
    print_warn,
)


# ---------------------------------------------------------------------------
# 顯示輔助
# ---------------------------------------------------------------------------


def banner(title: str) -> None:
    bar = "=" * 64
    print(color_text(bar, COLOR_GREEN))
    print(color_text(f" {title}", COLOR_GREEN))
    print(color_text(bar, COLOR_GREEN))


def section(title: str) -> None:
    print(color_text(f"\n>>> {title}", COLOR_YELLOW))


def info(text: str) -> None:
    print(f"    {text}")


@dataclass
class WalletStat:
    address: str
    skipped: bool = False
    token_collected: int = 0
    # 安全錢包 → 目標錢包：funding 送出的 native (wei)
    native_funded_wei: int = 0
    # 目標錢包 → 安全錢包：dust 回收的 native (wei)
    native_collected_wei: int = 0
    error: str = ""

    @property
    def native_net_wei(self) -> int:
        """實際淨歸集 = 回收 - 送出 (正值代表淨賺，負值代表 gas 損耗)。"""
        return self.native_collected_wei - self.native_funded_wei


# ---------------------------------------------------------------------------
# 單一錢包歸集
# ---------------------------------------------------------------------------


def consolidate_one(
    idx: int,
    total: int,
    target_pk: str,
    cfg: AppConfig,
    w3: Web3,
    safe: LocalAccount,
    token_contract,
    token_decimals: int,
    token_symbol: str,
) -> WalletStat:
    target = load_account(target_pk)
    section(f"[{idx}/{total}] 處理錢包 {target.address}")

    stat = WalletStat(address=target.address)

    # ------ Step 0: 餘額讀取 ------
    token_bal = token_contract.functions.balanceOf(target.address).call()
    native_bal = w3.eth.get_balance(target.address)

    info(
        f"目前餘額：{format_token(token_bal, token_decimals)} {token_symbol}  /  "
        f"{w3.from_wei(native_bal, 'ether')} {cfg.network.native}"
    )

    if token_bal < cfg.execution.min_token_amount:
        if cfg.execution.sweep_dust_when_no_token and native_bal > 0:
            print_warn("   未持有 token，但設定為仍要回收 native dust")
        else:
            print_warn("   未持有 token，跳過此錢包")
            stat.skipped = True
            return stat

    # ------ Step 1: 估算 gas 與 funding 金額 ------
    fee = fetch_gas_fee(w3, cfg)
    per_gas_price = fee.effective_price
    erc20_cost = cfg.gas.erc20_gas_limit * per_gas_price
    funding_amount = int(erc20_cost * cfg.gas.funding_gas_multiplier)

    info(
        f"gas 預估：每 gas {w3.from_wei(per_gas_price, 'gwei')} gwei，"
        f"ERC20 上限 {cfg.gas.erc20_gas_limit}，"
        f"預計 fund {w3.from_wei(funding_amount, 'ether')} {cfg.network.native}"
    )

    # 若目標錢包既有 native 已足夠，可省略 fund (例如重跑時)
    need_fund = funding_amount > native_bal
    if not need_fund:
        info("   目標錢包既有 native 已足夠支付 ERC20 transfer，略過 funding")

    # ------ Step 2: 由安全錢包 fund gas ------
    if token_bal >= cfg.execution.min_token_amount and need_fund:
        info(f"從安全錢包送 gas → {target.address}")
        if cfg.runtime.dry_run:
            print_warn("   [dry-run] 不實際送出 funding tx")
        else:
            tx = build_native_transfer(
                w3=w3,
                sender=safe,
                to_address=target.address,
                value_wei=funding_amount,
                fee=fee,
                chain_id=cfg.network.chain_id,
                gas_limit=cfg.gas.eth_gas_limit,
            )
            receipt = send_signed(w3, tx, safe, cfg.execution.tx_timeout_seconds)
            if receipt.status != 1:
                raise RuntimeError(f"funding tx 失敗: {receipt.transactionHash.hex()}")
            print_success(
                f"   funding 完成 → {explorer_link(cfg, receipt.transactionHash.hex())}"
            )
            stat.native_funded_wei = funding_amount
        time.sleep(cfg.execution.step_delay_seconds)

    # ------ Step 3: 目標錢包把 token 全部轉回 ------
    if token_bal >= cfg.execution.min_token_amount:
        info(
            f"從目標錢包送 {format_token(token_bal, token_decimals)} {token_symbol} → 安全錢包"
        )
        if cfg.runtime.dry_run:
            print_warn("   [dry-run] 不實際送出 token transfer")
        else:
            # 重新抓 fee：funding 後可能 baseFee 跳動
            fee_token = fetch_gas_fee(w3, cfg)
            tx = build_token_transfer(
                contract=token_contract,
                w3=w3,
                sender=target,
                to_address=safe.address,
                amount=token_bal,
                fee=fee_token,
                chain_id=cfg.network.chain_id,
                gas_limit=cfg.gas.erc20_gas_limit,
            )
            receipt = send_signed(w3, tx, target, cfg.execution.tx_timeout_seconds)
            if receipt.status != 1:
                raise RuntimeError(f"token transfer 失敗: {receipt.transactionHash.hex()}")
            print_success(
                f"   token transfer 完成 → {explorer_link(cfg, receipt.transactionHash.hex())}"
            )
            stat.token_collected = token_bal
        time.sleep(cfg.execution.step_delay_seconds)

        # ------ Step 4: 確認 token 餘額為 0 ------
        if not cfg.runtime.dry_run:
            remaining = token_contract.functions.balanceOf(target.address).call()
            if remaining > 0:
                raise RuntimeError(
                    f"轉帳後仍有 {format_token(remaining, token_decimals)} {token_symbol} 殘留"
                )
            print_success("   已確認 token 餘額為 0")

    # ------ Step 5: 把剩餘 native gas 全部轉回 ------
    fee_dust = fetch_gas_fee(w3, cfg)
    dust_per_gas = fee_dust.effective_price
    dust_cost = cfg.gas.eth_gas_limit * dust_per_gas
    current_native = w3.eth.get_balance(target.address)
    refundable = current_native - dust_cost - cfg.execution.dust_safety_buffer_wei

    if refundable <= 0:
        print_warn(
            f"   剩餘 native ({w3.from_wei(current_native, 'ether')}) 不足扣 gas，跳過 dust 回收"
        )
        return stat

    info(
        f"回收剩餘 {w3.from_wei(refundable, 'ether')} {cfg.network.native} → 安全錢包"
    )
    if cfg.runtime.dry_run:
        print_warn("   [dry-run] 不實際送出 dust refund")
        return stat

    tx = build_native_transfer(
        w3=w3,
        sender=target,
        to_address=safe.address,
        value_wei=refundable,
        fee=fee_dust,
        chain_id=cfg.network.chain_id,
        gas_limit=cfg.gas.eth_gas_limit,
    )
    receipt = send_signed(w3, tx, target, cfg.execution.tx_timeout_seconds)
    if receipt.status != 1:
        raise RuntimeError(f"dust refund tx 失敗: {receipt.transactionHash.hex()}")
    print_success(
        f"   dust 回收完成 → {explorer_link(cfg, receipt.transactionHash.hex())}"
    )
    stat.native_collected_wei = refundable
    return stat


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def main() -> int:
    try:
        cfg = load_config()
    except Exception as exc:
        print_error(f"設定載入失敗: {exc}", to_stderr=True)
        return 1

    banner("asset_relay — 接力式 ERC20 歸集工具")
    info(f"network         : {cfg.network.name} (chainId={cfg.network.chain_id})")
    info(f"rpc candidates  : {len(cfg.network.rpc_urls)} 個 (來自 utils/rpc.toml)")
    info(f"token           : {cfg.token.label} @ {cfg.token.address}")
    info(f"compromised qty : {len(cfg.compromised_keys)}")
    info(f"dry_run         : {cfg.runtime.dry_run}")

    try:
        w3 = build_web3(cfg)
    except Exception as exc:
        print_error(f"連線 RPC 失敗: {exc}", to_stderr=True)
        return 1

    info(f"rpc selected    : {cfg.network.chosen_url}")

    safe = load_account(cfg.safe_private_key)
    info(f"safe wallet     : {safe.address}")

    token_contract = get_token_contract(w3, cfg.token.address)
    symbol, decimals = get_token_meta(token_contract)
    info(f"token meta      : symbol={symbol}, decimals={decimals}")

    if not cfg.runtime.dry_run:
        print_warn("\n!! dry_run = false，將實際送出鏈上交易 !!")
        print_warn("   3 秒後開始，按 Ctrl+C 可中止")
        try:
            time.sleep(3)
        except KeyboardInterrupt:
            print_warn("已中止")
            return 0

    stats: List[WalletStat] = []
    total = len(cfg.compromised_keys)
    for idx, pk in enumerate(cfg.compromised_keys, 1):
        try:
            stat = consolidate_one(
                idx=idx,
                total=total,
                target_pk=pk,
                cfg=cfg,
                w3=w3,
                safe=safe,
                token_contract=token_contract,
                token_decimals=decimals,
                token_symbol=symbol,
            )
            stats.append(stat)
        except KeyboardInterrupt:
            print_warn("\n收到中斷訊號，停止後續錢包")
            break
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            print_error(f"   錢包處理失敗：{err_msg}", to_stderr=True)
            traceback.print_exc()
            stats.append(WalletStat(address="?", error=err_msg))
            if not cfg.runtime.continue_on_error:
                print_error("continue_on_error = false，中止流程", to_stderr=True)
                break

        if idx < total:
            info(f"-- 等待 {cfg.execution.wallet_delay_seconds}s 後處理下一個錢包 --")
            time.sleep(cfg.execution.wallet_delay_seconds)

    # ------ 總結 ------
    banner("執行結束")
    succ = sum(1 for s in stats if not s.error and not s.skipped)
    skipped = sum(1 for s in stats if s.skipped)
    failed = sum(1 for s in stats if s.error)
    total_token = sum(s.token_collected for s in stats)
    total_funded = sum(s.native_funded_wei for s in stats)
    total_collected = sum(s.native_collected_wei for s in stats)
    net_native = total_collected - total_funded

    info(f"成功: {succ}    跳過: {skipped}    失敗: {failed}")
    info(f"歸集 token       : {format_token(total_token, decimals)} {symbol}")
    info(f"送出 funding     : {w3.from_wei(total_funded, 'ether')} {cfg.network.native}")
    info(f"回收 dust        : {w3.from_wei(total_collected, 'ether')} {cfg.network.native}")
    if net_native >= 0:
        net_str = (
            f"淨歸集 native    : +{w3.from_wei(net_native, 'ether')} {cfg.network.native}  "
            f"(回收 > 送出，從錢包額外收回)"
        )
        print_success(f"    {net_str}")
    else:
        net_str = (
            f"淨歸集 native    : -{w3.from_wei(-net_native, 'ether')} {cfg.network.native}  "
            f"(送出 > 回收，差額為實際 gas 花費)"
        )
        print_warn(f"    {net_str}")

    if failed > 0:
        print_error("有錢包處理失敗，請檢查上方訊息", to_stderr=True)
        return 2
    print_success("全部完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
