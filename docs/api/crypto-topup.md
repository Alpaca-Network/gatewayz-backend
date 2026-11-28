# Stablecoin top-up (for autonomous agents)

An agent that owns an EVM wallet can create a Gatewayz account, fund it with
USDC or USDT and call models without a human, a card or an email.

1 token = 1 USD of credits. Supported today (when enabled on the deployment):

| Chain key | Network | Tokens | Confirmations (default) |
|---|---|---|---|
| `base` | Base mainnet (chain id 8453) | USDC | 30 blocks (~60 s) |
| `ethereum` | Ethereum mainnet (chain id 1) | USDC, USDT | 12 blocks (~2.5 min) |

Always read the live list from `GET /v1/credits/crypto/config`; a deployment
can turn chains or tokens off. A Base Sepolia testnet entry (`base-sepolia`)
exists but is off unless the operator enables it.

Token contracts (verified against the issuers' own pages):

| Chain | Token | Contract | Decimals | Source |
|---|---|---|---|---|
| Base | USDC | `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913` | 6 | [Circle](https://developers.circle.com/stablecoins/usdc-contract-addresses) |
| Ethereum | USDC | `0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48` | 6 | [Circle](https://developers.circle.com/stablecoins/usdc-contract-addresses) |
| Ethereum | USDT | `0xdAC17F958D2ee523a2206206994597C13D831ec7` | 6 | [Tether](https://tether.to/en/supported-protocols/), [Etherscan](https://etherscan.io/token/0xdac17f958d2ee523a2206206994597c13d831ec7) |
| Base Sepolia | USDC | `0x036CbD53842c5426634e7929541eC2318f3dCF7e` | 6 | [Circle](https://developers.circle.com/stablecoins/usdc-on-test-networks) |

## The flow

### 1. Sign up with the wallet (SIWE)

```bash
curl -s -X POST https://api.gatewayz.ai/auth/wallet/nonce \
  -H "Content-Type: application/json" \
  -d '{"wallet_address": "0xYourWalletAddress"}'
# -> {"data": {"message": "gatewayz.ai wants you to sign in ...", "expires_in": 300}}
```

Sign `data.message` exactly as returned with `personal_sign` (EIP-191), then:

```bash
curl -s -X POST https://api.gatewayz.ai/auth/wallet/verify \
  -H "Content-Type: application/json" \
  -d '{"wallet_address": "0xYourWalletAddress", "message": "<the message>", "signature": "0x..."}'
# -> {"api_key": "gw_...", "user_id": 123, "is_new_user": true, ...}
```

The wallet is now linked to the account. Only a linked wallet can fund it:
link more with `POST /auth/wallet/link/nonce` + `POST /auth/wallet/link`
(see [api.md](../api.md#wallet-authentication-siwe)). SIWE proves control of
an externally owned account (EOA), and the same EOA address works on every EVM
chain.

### 2. Read how to pay

```bash
curl -s https://api.gatewayz.ai/v1/credits/crypto/config
```

```json
{
  "success": true,
  "data": {
    "enabled": true,
    "usd_per_token": "1",
    "min_usd_per_claim": "1.000000",
    "max_usd_per_claim": "500.000000",
    "daily_cap_usd_per_account": "1000.000000",
    "chains": [
      {
        "chain": "base",
        "name": "Base",
        "family": "evm",
        "chain_id": 8453,
        "testnet": false,
        "treasury_address": "0xTreasuryAddressFromThisResponse",
        "required_confirmations": 30,
        "approx_block_time_seconds": 2,
        "tokens": [
          {"symbol": "USDC", "contract_address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "decimals": 6}
        ]
      }
    ]
  }
}
```

No API key is needed for this endpoint. Use the `treasury_address` from the
response, never one copied from elsewhere.

### 3. Send the stablecoin

From the linked wallet, call the token contract's
`transfer(treasury_address, amount)`. `amount` is in base units:
`5 USDC = 5 * 10**6 = 5000000`. Example with Foundry's `cast`:

```bash
cast send 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913 \
  "transfer(address,uint256)" 0xTreasuryAddressFromConfig 5000000 \
  --rpc-url https://mainnet.base.org --private-key "$AGENT_WALLET_KEY"
```

Rules (a transfer that breaks them is **not** credited automatically):

* Send **from a wallet linked to your account**. Withdrawals from an exchange
  come from the exchange's address and cannot be matched to you.
* Send only a listed token on its listed chain, to that chain's treasury.
* Keep each claim between the per-claim minimum and maximum, and within the
  daily cap per account (resets 00:00 UTC). Over the maximum is not credited
  and needs support; over the daily cap is not recorded, so claim it again
  after the reset.
* One transaction may contain several transfers to the treasury (e.g. a batch);
  every transfer from your linked wallets is counted and the total is credited.

### 4. Claim it

```bash
curl -s -X POST https://api.gatewayz.ai/v1/credits/crypto/claim \
  -H "Authorization: Bearer $GATEWAYZ_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"chain": "base", "tx_hash": "0xYourTransactionHash"}'
```

Only `chain` and `tx_hash` are read. Amount, sender and recipient all come
from the chain.

**200, credited:**

```json
{
  "success": true,
  "data": {
    "status": "credited",
    "chain": "base",
    "tx_hash": "0x...",
    "credited_usd": "5.000000",
    "newly_credited_usd": "5.000000",
    "block_number": 12345678,
    "confirmations": 31,
    "transfers": [
      {"log_index": 7, "token": "USDC", "from": "0x...", "amount_raw": "5000000", "amount_usd": "5.000000"}
    ]
  }
}
```

Claiming the same transaction again returns 200 with
`"status": "already_credited"` and `"newly_credited_usd": "0.000000"`. A
transfer is credited exactly once, so retrying is always safe.

**202, pending:** the transaction is not mined yet or not deep enough. Wait
`retry_after_seconds` (also sent as the `Retry-After` header) and claim again.

```json
{
  "success": false,
  "data": {
    "status": "pending",
    "reason": "confirmations",
    "confirmations": 12,
    "required_confirmations": 30,
    "retry_after_seconds": 36,
    "message": "Waiting for confirmations (12/30). Retry after 36 seconds."
  }
}
```

`"reason": "not_found"` means the node does not know the transaction yet.
`"status": "processing"` (202) means another request is crediting it right now.

**Errors** use the API's error format:

```json
{"error": {"type": "payment_verification_error", "code": "sender_not_linked", "message": "..."}}
```

| HTTP | `code` | Meaning |
|---|---|---|
| 400 | `invalid_tx_hash` | Not a `0x` + 64 hex hash |
| 400 | `unsupported_chain` | Unknown chain, or not enabled |
| 403 | `sender_not_linked` | The transfer came from a wallet not linked to this account |
| 404 | `crypto_topup_disabled` | Top-ups are off on this deployment |
| 409 | `tx_already_claimed` | Another account already claimed this transaction |
| 422 | `tx_failed` | The transaction reverted (receipt status 0) |
| 422 | `no_token_transfer` | No transfer of a supported token in the transaction |
| 422 | `unsupported_token` | A transfer to the treasury, but not of a listed token on this chain |
| 422 | `wrong_recipient` | A supported token was moved, but not to the treasury |
| 422 | `amount_below_minimum` / `amount_above_maximum` | Outside the per-claim limits |
| 422 | `daily_cap_exceeded` | Would exceed the daily cap; retry after `retry_after_seconds` |
| 429 | (type `endpoint_rate_limit`) | Too many claims (per key and per IP); see `Retry-After` |
| 502 | `credit_failed` | Verified and recorded, credit not added yet: claim again |
| 503 | `chain_unavailable` / `temporarily_unavailable` | Retry after `retry_after_seconds` |

### 5. Check the balance and history

```bash
curl -s https://api.gatewayz.ai/user/balance -H "Authorization: Bearer $GATEWAYZ_API_KEY"
curl -s "https://api.gatewayz.ai/v1/credits/crypto/claims?limit=20" \
  -H "Authorization: Bearer $GATEWAYZ_API_KEY"
```

The ledger entry (`GET /user/credit-transactions`) has
`transaction_type: "crypto_topup"` with the chain, token, tx hash, log index
and sender in its metadata.

### 6. Call a model

```bash
curl -s https://api.gatewayz.ai/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAYZ_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": "Hello"}]}'
```

## Security model (for operators)

* Only on-chain data is trusted: receipt `status == 1`; `Transfer` logs
  (topic0 `0xddf252ad...b3ef`) emitted by the configured token contract;
  `to` = the configured treasury; `from` = a wallet linked to the caller;
  confirmations = head block - receipt block + 1 >= the chain's threshold.
  Logs flagged `removed` are ignored. The RPC's `eth_chainId` must match the
  chain, so a misconfigured RPC URL never credits anything.
* USDT's `transfer()` returns no boolean (non-standard ERC-20). That does not
  matter: verification reads the emitted `Transfer` log, not a return value.
* Double-spend: every credited transfer is a `crypto_topups` row with
  `UNIQUE (chain, tx_hash, log_index)`, written by
  `crypto_topup_record_claim` under the users row lock **before** the credit.
  The credit goes through `add_credits_to_user` -> `atomic_add_credits`
  (the Stripe top-up path), idempotent on a request id derived from the
  transfers. A transaction recorded for one account is refused for any other.
* Reorg safety: confirmations per chain; the block number and hash are stored.
* No admin endpoint can credit an arbitrary transaction.
* RPC URLs (which may hold provider keys) are never logged or returned;
  errors carry codes, not internals. Grants at or above
  `CRYPTO_TOPUP_ALERT_USD` raise a Sentry warning.

Configuration (env, server-only) is documented in
`src/config/crypto_topup.py`.
