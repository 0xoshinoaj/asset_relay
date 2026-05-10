"""鏈上互動工具：建立 web3、估算 gas、簽名/送出交易。

RPC 連線與 PoA middleware 由 utils/rpc_profiles 統一處理，本檔只關注
交易組裝、gas 估算、收單。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from eth_account import Account
from eth_account.signers.local import LocalAccount
from web3 import Web3
from web3.exceptions import TransactionNotFound  # noqa: F401  (留給呼叫端使用)
from web3.types import TxParams, TxReceipt

from utils.config import AppConfig
from utils.rpc_profiles import (
    format_explorer_tx,
    make_web3,
    pick_first_healthy_rpc,
)


# 最小 ERC20 ABI (balanceOf / transfer / decimals / symbol)
ERC20_ABI = [
    {
        "constant": True,
        "inputs": [{"name": "_owner", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "balance", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "constant": False,
        "inputs": [
            {"name": "_to", "type": "address"},
            {"name": "_value", "type": "uint256"},
        ],
        "name": "transfer",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [],
        "name": "decimals",
        "outputs": [{"name": "", "type": "uint8"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [],
        "name": "symbol",
        "outputs": [{"name": "", "type": "string"}],
        "stateMutability": "view",
        "type": "function",
    },
]


# ---------------------------------------------------------------------------
# Gas pricing
# ---------------------------------------------------------------------------


@dataclass
class GasFee:
    """統一描述一筆交易的 gas 計價方式。"""

    use_eip1559: bool
    # legacy
    gas_price: Optional[int] = None
    # EIP-1559
    max_fee_per_gas: Optional[int] = None
    max_priority_fee_per_gas: Optional[int] = None

    @property
    def effective_price(self) -> int:
        """單位 gas 在最壞情況下會被收的價格 (用來估算 fund 金額)。"""
        if self.use_eip1559:
            assert self.max_fee_per_gas is not None
            return self.max_fee_per_gas
        assert self.gas_price is not None
        return self.gas_price

    def apply(self, tx: TxParams) -> TxParams:
        if self.use_eip1559:
            tx["maxFeePerGas"] = self.max_fee_per_gas
            tx["maxPriorityFeePerGas"] = self.max_priority_fee_per_gas
            tx["type"] = 2
        else:
            tx["gasPrice"] = self.gas_price
        return tx


def fetch_gas_fee(w3: Web3, cfg: AppConfig) -> GasFee:
    """讀取當前鏈狀態並依設定回傳 GasFee。"""

    multiplier = cfg.gas.gas_price_multiplier

    if cfg.gas.use_eip1559:
        try:
            latest = w3.eth.get_block("latest")
            base_fee = latest.get("baseFeePerGas")
            if base_fee is not None:
                try:
                    priority = w3.eth.max_priority_fee
                except Exception:
                    priority = w3.to_wei(2, "gwei")
                max_priority = int(priority * multiplier)
                max_fee = int(base_fee * 2 * multiplier) + max_priority
                return GasFee(
                    use_eip1559=True,
                    max_fee_per_gas=max_fee,
                    max_priority_fee_per_gas=max_priority,
                )
        except Exception:
            pass  # fallback to legacy

    gas_price = int(w3.eth.gas_price * multiplier)
    return GasFee(use_eip1559=False, gas_price=gas_price)


# ---------------------------------------------------------------------------
# Web3 builder
# ---------------------------------------------------------------------------


def build_web3(cfg: AppConfig) -> Web3:
    """從 utils/rpc.toml 的候選 url 依序測連，挑第一個健康的 RPC，並注入 PoA middleware。

    成功時會把選用的 url 寫回 cfg.network.chosen_url 供呼叫端顯示。
    """
    timeout = cfg.execution.rpc_health_timeout_seconds
    chosen_url = pick_first_healthy_rpc(
        cfg.network.chain_key, timeout_seconds=timeout
    )
    w3 = make_web3(chosen_url, cfg.network.profile, timeout_seconds=timeout)
    cfg.network.chosen_url = chosen_url
    return w3


def load_account(private_key: str) -> LocalAccount:
    return Account.from_key(private_key)


def get_token_contract(w3: Web3, token_address: str):
    return w3.eth.contract(address=Web3.to_checksum_address(token_address), abi=ERC20_ABI)


# ---------------------------------------------------------------------------
# 交易組裝 / 送出
# ---------------------------------------------------------------------------


def _base_tx(w3: Web3, sender: LocalAccount, gas_limit: int, fee: GasFee, chain_id: int) -> TxParams:
    tx: TxParams = {
        "from": sender.address,
        "nonce": w3.eth.get_transaction_count(sender.address, "pending"),
        "gas": gas_limit,
        "chainId": chain_id,
    }
    return fee.apply(tx)


def build_native_transfer(
    w3: Web3,
    sender: LocalAccount,
    to_address: str,
    value_wei: int,
    fee: GasFee,
    chain_id: int,
    gas_limit: int = 21_000,
) -> TxParams:
    tx = _base_tx(w3, sender, gas_limit, fee, chain_id)
    tx["to"] = Web3.to_checksum_address(to_address)
    tx["value"] = value_wei
    return tx


def build_token_transfer(
    contract,
    w3: Web3,
    sender: LocalAccount,
    to_address: str,
    amount: int,
    fee: GasFee,
    chain_id: int,
    gas_limit: int,
) -> TxParams:
    # 重要：fee 必須在 build_transaction 之前塞進 dict，
    # 否則 web3.py 會自動去 get_block("latest") 算預設 fee，
    # 在 PoA 鏈 (BSC / Polygon) 上會直接撞 ExtraDataLengthError。
    base: TxParams = {
        "from": sender.address,
        "nonce": w3.eth.get_transaction_count(sender.address, "pending"),
        "gas": gas_limit,
        "chainId": chain_id,
    }
    fee.apply(base)
    tx = contract.functions.transfer(
        Web3.to_checksum_address(to_address), amount
    ).build_transaction(base)
    return tx


def send_signed(
    w3: Web3,
    tx: TxParams,
    sender: LocalAccount,
    timeout: int,
) -> TxReceipt:
    signed = sender.sign_transaction(tx)
    raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
    tx_hash = w3.eth.send_raw_transaction(raw)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=timeout)
    return receipt


def explorer_link(cfg: AppConfig, tx_hash: str) -> str:
    """組瀏覽器連結；若該鏈未設定 explorer_tx_url 則回傳 tx_hash 本身。"""
    url = format_explorer_tx(cfg.network.profile, tx_hash)
    return url or tx_hash


# ---------------------------------------------------------------------------
# 高階查詢
# ---------------------------------------------------------------------------


def get_token_meta(contract) -> tuple[str, int]:
    """讀取 (symbol, decimals)；任一失敗回 fallback。"""
    try:
        symbol = contract.functions.symbol().call()
    except Exception:
        symbol = "TOKEN"
    try:
        decimals = int(contract.functions.decimals().call())
    except Exception:
        decimals = 18
    return symbol, decimals


def format_token(amount: int, decimals: int) -> str:
    if decimals <= 0:
        return str(amount)
    whole = amount // (10**decimals)
    frac = amount % (10**decimals)
    if frac == 0:
        return f"{whole}"
    frac_str = f"{frac:0{decimals}d}".rstrip("0")
    return f"{whole}.{frac_str}"
