"""Stablecoin top-up configuration (src/services/billing/crypto_topup.py).

Two layers:

* ``CHAIN_REGISTRY`` -- facts that never change per deployment: chain ids,
  block times and the token contracts. Token contracts are code, not env:
  they are public, verified once against the issuers' own pages (cited in
  docs/api/crypto-topup.md), and a mistyped or swapped contract address is
  the one setting that could credit a worthless token, so it is not
  something an env var should be able to change.
* Env vars -- what each deployment chooses: the master switch, which chains
  are on, the RPC URL and treasury address per chain, confirmations and the
  amount limits. Read on every call (cheap) so a config change needs no code
  path to reload and tests can use ``monkeypatch.setenv``.

Every chain has a ``family``. Only ``"evm"`` exists today; a non-EVM chain
(the planned Cardano stablecoin, V2) is added as a new registry entry with its
own family, address/tx-hash validation and verifier, without touching the EVM
code path.

Env vars (all server-only; never exposed to a browser bundle):

``CRYPTO_TOPUP_ENABLED``                 master switch, default ``false``
``CRYPTO_TOPUP_<CHAIN>_ENABLED``         per chain; base/ethereum default
                                         ``true``, base-sepolia ``false``
``CRYPTO_TOPUP_RPC_URL_<CHAIN>``         JSON-RPC endpoint (may embed a
                                         provider key: never logged)
``CRYPTO_TREASURY_ADDRESS_<CHAIN>``      the address transfers must go to
``CRYPTO_TOPUP_CONFIRMATIONS_<CHAIN>``   blocks; default per registry
``CRYPTO_TOPUP_TOKENS_<CHAIN>``          optional comma list of enabled token
                                         symbols (default: all of the chain's)
``CRYPTO_TOPUP_MIN_USD``                 per claim, default ``1``
``CRYPTO_TOPUP_MAX_USD``                 per claim, default ``500``
``CRYPTO_TOPUP_DAILY_CAP_USD``           per account per UTC day, default
                                         ``1000``
``CRYPTO_TOPUP_ALERT_USD``               grants at or above this raise a Sentry
                                         alert, default ``250``

``<CHAIN>`` is the chain key upper-cased with ``-`` as ``_``
(``base-sepolia`` -> ``BASE_SEPOLIA``). A chain is *available* only when it is
enabled AND has a valid treasury address AND an RPC URL.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

EVM = "evm"

_EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_ZERO_ADDRESS = "0x" + "0" * 40


@dataclass(frozen=True)
class TokenSpec:
    symbol: str
    address: str  # checksummed, as published by the issuer
    decimals: int


@dataclass(frozen=True)
class ChainSpec:
    key: str
    name: str
    family: str
    chain_id: int
    block_time_seconds: int
    default_confirmations: int
    default_enabled: bool
    testnet: bool
    tokens: tuple[TokenSpec, ...]
    explorer_tx_url: str = ""


# Sources (verified 2026-11-28, decimals() read on-chain = 6 for all four):
#   USDC: https://developers.circle.com/stablecoins/usdc-contract-addresses
#   USDC testnet: https://developers.circle.com/stablecoins/usdc-on-test-networks
#   USDT: https://tether.to/en/supported-protocols/ ->
#         https://etherscan.io/token/0xdac17f958d2ee523a2206206994597c13d831ec7
CHAIN_REGISTRY: dict[str, ChainSpec] = {
    "base": ChainSpec(
        key="base",
        name="Base",
        family=EVM,
        chain_id=8453,
        block_time_seconds=2,
        # ~60 s. Base is an OP-stack rollup with a single sequencer; reorgs of
        # unsafe blocks are rare and shallow. 30 blocks is well past them
        # without making an agent wait for L1 finality (~15+ min).
        default_confirmations=30,
        default_enabled=True,
        testnet=False,
        tokens=(TokenSpec("USDC", "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", 6),),
        explorer_tx_url="https://basescan.org/tx/",
    ),
    "ethereum": ChainSpec(
        key="ethereum",
        name="Ethereum",
        family=EVM,
        chain_id=1,
        block_time_seconds=12,
        # ~2.4 min. Post-merge reorgs deeper than 1-2 blocks need a finality
        # failure; with a per-claim cap 12 blocks is the usual exchange-grade
        # depth. Waiting for the `finalized` tag (~13 min) is safer but slower;
        # raise CRYPTO_TOPUP_CONFIRMATIONS_ETHEREUM to ~64 to get that.
        default_confirmations=12,
        default_enabled=True,
        testnet=False,
        tokens=(
            TokenSpec("USDC", "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", 6),
            # USDT's transfer() returns no bool (non-standard ERC-20). That does
            # not matter here: we verify the emitted Transfer log, never a
            # return value.
            TokenSpec("USDT", "0xdAC17F958D2ee523a2206206994597C13D831ec7", 6),
        ),
        explorer_tx_url="https://etherscan.io/tx/",
    ),
    "base-sepolia": ChainSpec(
        key="base-sepolia",
        name="Base Sepolia (testnet)",
        family=EVM,
        chain_id=84532,
        block_time_seconds=2,
        default_confirmations=5,
        default_enabled=False,
        testnet=True,
        tokens=(TokenSpec("USDC", "0x036CbD53842c5426634e7929541eC2318f3dCF7e", 6),),
        explorer_tx_url="https://sepolia.basescan.org/tx/",
    ),
}


@dataclass(frozen=True)
class ChainConfig:
    """A chain as this deployment runs it. ``rpc_url`` is a secret-bearing
    value: never log it, never return it."""

    spec: ChainSpec
    enabled: bool
    rpc_url: str | None
    treasury_address: str | None  # lower-case; None when missing/invalid
    confirmations: int
    tokens: tuple[TokenSpec, ...] = field(default_factory=tuple)

    @property
    def available(self) -> bool:
        return bool(self.enabled and self.rpc_url and self.treasury_address and self.tokens)

    def token_by_address(self, address: str) -> TokenSpec | None:
        lowered = address.lower()
        for token in self.tokens:
            if token.address.lower() == lowered:
                return token
        return None


@dataclass(frozen=True)
class Limits:
    min_usd: Decimal
    max_usd: Decimal
    daily_cap_usd: Decimal
    alert_usd: Decimal


def env_suffix(chain_key: str) -> str:
    return chain_key.upper().replace("-", "_")


def _env(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _bool_env(name: str, default: bool) -> bool:
    value = _env(name)
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    try:
        value = int(_env(name) or default)
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def _usd_env(name: str, default: str) -> Decimal:
    try:
        value = Decimal(_env(name) or default)
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(default)
    if not value.is_finite() or value <= 0:
        return Decimal(default)
    return value


def topup_enabled() -> bool:
    return _bool_env("CRYPTO_TOPUP_ENABLED", False)


def _eip55_valid(address: str) -> bool:
    """EIP-55 checksum check for a mixed-case address (eth_utils ships with
    web3, already a dependency)."""
    from eth_utils import is_checksum_address

    return bool(is_checksum_address(address))


def normalize_evm_treasury(value: str | None) -> str | None:
    """A treasury address in lower case, or None if missing or invalid.

    All-lower or all-upper hex is accepted as is; mixed case must carry a valid
    EIP-55 checksum (a mistyped character is then caught). The zero address is
    refused.
    """
    if not value or not _EVM_ADDRESS_RE.match(value):
        return None
    body = value[2:]
    if body != body.lower() and body != body.upper() and not _eip55_valid(value):
        return None
    lowered = value.lower()
    if lowered == _ZERO_ADDRESS:
        return None
    return lowered


def to_checksum(address: str) -> str:
    from eth_utils import to_checksum_address

    return str(to_checksum_address(address))


def _treasury(spec: ChainSpec) -> str | None:
    raw = _env(f"CRYPTO_TREASURY_ADDRESS_{env_suffix(spec.key)}")
    if spec.family == EVM:
        return normalize_evm_treasury(raw)
    return None  # pragma: no cover - no non-EVM family yet


def _tokens(spec: ChainSpec) -> tuple[TokenSpec, ...]:
    raw = _env(f"CRYPTO_TOPUP_TOKENS_{env_suffix(spec.key)}")
    if raw is None:
        return spec.tokens
    wanted = {part.strip().upper() for part in raw.split(",") if part.strip()}
    return tuple(t for t in spec.tokens if t.symbol.upper() in wanted)


def chain_config(chain_key: str) -> ChainConfig | None:
    """The deployment's config for one chain, or None for an unknown key."""
    spec = CHAIN_REGISTRY.get(chain_key)
    if spec is None:
        return None
    suffix = env_suffix(spec.key)
    return ChainConfig(
        spec=spec,
        enabled=_bool_env(f"CRYPTO_TOPUP_{suffix}_ENABLED", spec.default_enabled),
        rpc_url=_env(f"CRYPTO_TOPUP_RPC_URL_{suffix}"),
        treasury_address=_treasury(spec),
        confirmations=_int_env(f"CRYPTO_TOPUP_CONFIRMATIONS_{suffix}", spec.default_confirmations),
        tokens=_tokens(spec),
    )


def available_chains() -> list[ChainConfig]:
    configs = (chain_config(key) for key in CHAIN_REGISTRY)
    return [c for c in configs if c is not None and c.available]


def limits() -> Limits:
    return Limits(
        min_usd=_usd_env("CRYPTO_TOPUP_MIN_USD", "1"),
        max_usd=_usd_env("CRYPTO_TOPUP_MAX_USD", "500"),
        daily_cap_usd=_usd_env("CRYPTO_TOPUP_DAILY_CAP_USD", "1000"),
        alert_usd=_usd_env("CRYPTO_TOPUP_ALERT_USD", "250"),
    )
