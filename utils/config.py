"""統一載入 config.toml / .env / 私鑰清單；RPC 設定走 utils/rpc.toml。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from dotenv import load_dotenv

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore

from utils.rpc_profiles import ChainProfile, get_chain_profile


PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Dataclass 定義
# ---------------------------------------------------------------------------


@dataclass
class NetworkConfig:
    """包裝 utils/rpc.toml 內的 ChainProfile，並記錄健康檢查挑出的 url。"""

    chain_key: str
    profile: ChainProfile
    chosen_url: Optional[str] = None  # build_web3 健康檢查後填上

    @property
    def name(self) -> str:
        return self.profile.name

    @property
    def chain_id(self) -> int:
        return self.profile.chain_id

    @property
    def native(self) -> str:
        return self.profile.native_symbol

    @property
    def poa(self) -> bool:
        return self.profile.poa

    @property
    def explorer_tx_url(self) -> Optional[str]:
        return self.profile.explorer_tx_url

    @property
    def rpc_urls(self) -> tuple[str, ...]:
        return self.profile.urls


@dataclass
class GasConfig:
    erc20_gas_limit: int = 100_000
    eth_gas_limit: int = 21_000
    gas_price_multiplier: float = 1.15
    funding_gas_multiplier: float = 1.4
    use_eip1559: bool = True


@dataclass
class ExecutionConfig:
    step_delay_seconds: float = 3.0
    wallet_delay_seconds: float = 5.0
    tx_timeout_seconds: int = 240
    confirmations: int = 1
    min_token_amount: int = 1
    dust_safety_buffer_wei: int = 0
    sweep_dust_when_no_token: bool = False
    rpc_health_timeout_seconds: float = 5.0


@dataclass
class RuntimeConfig:
    dry_run: bool = True
    continue_on_error: bool = True


@dataclass
class TokenConfig:
    address: str
    label: str = "TOKEN"


@dataclass
class AppConfig:
    network: NetworkConfig
    token: TokenConfig
    gas: GasConfig
    execution: ExecutionConfig
    runtime: RuntimeConfig
    safe_private_key: str
    compromised_keys: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def _read_toml(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"找不到設定檔: {path}")
    with path.open("rb") as fp:
        return tomllib.load(fp)


def _normalize_pk(raw: str) -> str:
    pk = raw.strip()
    if not pk:
        return ""
    if pk.startswith(("0x", "0X")):
        pk = pk[2:]
    return "0x" + pk.lower()


def _load_compromised_keys(path: Path) -> List[str]:
    if not path.exists():
        raise FileNotFoundError(
            f"找不到被盜錢包私鑰清單: {path}\n"
            f"請複製 compromised_keys.txt.example 為 {path.name} 並填入私鑰"
        )
    keys: List[str] = []
    seen = set()
    with path.open("r", encoding="utf-8") as fp:
        for lineno, raw_line in enumerate(fp, 1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            pk = _normalize_pk(line)
            if len(pk) != 66:
                raise ValueError(f"{path.name} 第 {lineno} 行私鑰格式錯誤 (應為 64 hex)")
            if pk in seen:
                raise ValueError(f"{path.name} 第 {lineno} 行私鑰重複")
            seen.add(pk)
            keys.append(pk)
    if not keys:
        raise ValueError(f"{path.name} 內沒有任何有效私鑰")
    return keys


def load_config(
    config_path: Optional[Path] = None,
    env_path: Optional[Path] = None,
) -> AppConfig:
    """載入並驗證所有設定。"""

    config_path = config_path or PROJECT_ROOT / "config.toml"
    env_path = env_path or PROJECT_ROOT / ".env"

    load_dotenv(env_path)

    raw_cfg = _read_toml(config_path)

    # ----- network 區段：只讀 chain key，profile 由 utils/rpc.toml 提供 -----
    net_section = raw_cfg.get("network", {})
    chain_key = net_section.get("chain") or net_section.get("active")
    if not chain_key:
        raise ValueError(
            "config.toml [network].chain 未設定 (對應 utils/rpc.toml 的 [chains.<key>])"
        )
    try:
        profile = get_chain_profile(chain_key)
    except ValueError as exc:
        raise ValueError(f"network 設定錯誤：{exc}") from exc

    network = NetworkConfig(chain_key=chain_key, profile=profile)

    # ----- token -----
    token_raw = raw_cfg.get("token", {})
    token_addr = token_raw.get("address", "")
    if not token_addr or not token_addr.startswith("0x") or len(token_addr) != 42:
        raise ValueError("config.toml [token].address 未正確設定")
    token = TokenConfig(address=token_addr, label=token_raw.get("label", "TOKEN"))

    # ----- gas -----
    gas_raw = raw_cfg.get("gas", {})
    gas = GasConfig(
        erc20_gas_limit=int(gas_raw.get("erc20_gas_limit", 100_000)),
        eth_gas_limit=int(gas_raw.get("eth_gas_limit", 21_000)),
        gas_price_multiplier=float(gas_raw.get("gas_price_multiplier", 1.15)),
        funding_gas_multiplier=float(gas_raw.get("funding_gas_multiplier", 1.4)),
        use_eip1559=bool(gas_raw.get("use_eip1559", True)),
    )

    # ----- execution -----
    exec_raw = raw_cfg.get("execution", {})
    execution = ExecutionConfig(
        step_delay_seconds=float(exec_raw.get("step_delay_seconds", 3)),
        wallet_delay_seconds=float(exec_raw.get("wallet_delay_seconds", 5)),
        tx_timeout_seconds=int(exec_raw.get("tx_timeout_seconds", 240)),
        confirmations=int(exec_raw.get("confirmations", 1)),
        min_token_amount=int(exec_raw.get("min_token_amount", 1)),
        dust_safety_buffer_wei=int(exec_raw.get("dust_safety_buffer_wei", 0)),
        sweep_dust_when_no_token=bool(exec_raw.get("sweep_dust_when_no_token", False)),
        rpc_health_timeout_seconds=float(exec_raw.get("rpc_health_timeout_seconds", 5.0)),
    )

    # ----- runtime -----
    runtime_raw = raw_cfg.get("runtime", {})
    runtime = RuntimeConfig(
        dry_run=bool(runtime_raw.get("dry_run", True)),
        continue_on_error=bool(runtime_raw.get("continue_on_error", True)),
    )

    # ----- safe wallet (.env) -----
    safe_pk_env = os.getenv("SAFE_WALLET_PRIVATE_KEY", "").strip()
    if not safe_pk_env:
        raise ValueError(".env 缺少 SAFE_WALLET_PRIVATE_KEY")
    safe_pk = _normalize_pk(safe_pk_env)
    if len(safe_pk) != 66:
        raise ValueError("SAFE_WALLET_PRIVATE_KEY 格式錯誤 (應為 64 hex)")

    # ----- compromised keys -----
    keys_file_name = raw_cfg.get("paths", {}).get("keys_file", "compromised_keys.txt")
    keys_path = PROJECT_ROOT / keys_file_name
    compromised = _load_compromised_keys(keys_path)

    return AppConfig(
        network=network,
        token=token,
        gas=gas,
        execution=execution,
        runtime=runtime,
        safe_private_key=safe_pk,
        compromised_keys=compromised,
    )
