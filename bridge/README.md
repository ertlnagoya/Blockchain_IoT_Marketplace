# bridge — Marketplace VC Bridge service (v2)

Listens to `Merchandise.Purchase` events on the Hardhat chain and
forwards each purchase to the SSI publisher so the buyer can claim a
**PurchaseViewerVC**.

## Status

Milestones M2–M6 are implemented (see [Milestones](#milestones)).
The hands-on page is
[Marketplace VC Bridge](https://www.ertl.jp/iw3ip.github.io/hands-on/marketplace-vc-bridge/).
See the design spec at
[`iw3ip.github.io/docs/design/marketplace-vc-bridge-spec.md`](https://iw3ip.github.io/design/marketplace-vc-bridge-spec/)
for the full v1/v2 architecture and milestones.

## Role in v2

```
Merchandise.Purchase event
        │
        ▼
   bridge (this service)
        │  POST /marketplace/claim
        ▼
   publisher (FastAPI, ssi/)
        │  OID4VCI offer
        ▼
   iw3ip-wallet (PurchaseViewerVC)
```

v1 (encryptURI → decrypt) keeps running in parallel; bridge does **not**
modify any on-chain state.

## Layout

```
bridge/
├── README.md              ← this file
├── package.json           ← Node dependencies (M2)
├── tsconfig.json
├── Dockerfile             ← compose-friendly image (M2)
├── src/
│   ├── index.ts           ← entrypoint, env loading
│   ├── listener.ts        ← ethers.js Purchase event subscription
│   ├── publisher_client.ts ← HTTP client for /marketplace/claim
│   └── config.ts
└── test/
    └── publisher_client.test.ts ← vitest smoke test
```

## Environment variables

Defaults below are the ones `infra/docker-compose.yml` sets for the
`mv-bridge` profile. When run outside compose, `src/config.ts` falls
back to `http://hardhat:8545` for `BRIDGE_HARDHAT_RPC` and to
`BRIDGE_PUBLISHER_URL` for `BRIDGE_PUBLIC_PUBLISHER_URL`.

| Var | Default (compose) | Meaning |
| --- | --- | --- |
| `BRIDGE_HARDHAT_RPC` | `http://host.docker.internal:8545` | RPC endpoint for the local chain (Hardhat runs on the host via `npx hardhat node`) |
| `BRIDGE_IOT_MARKET_ADDRESS` | (required) | `IoTMarket` contract address; bridge enumerates Merchandise from it |
| `BRIDGE_PUBLISHER_URL` | `http://publisher:8080` | publisher base URL (container network) |
| `BRIDGE_PUBLIC_PUBLISHER_URL` | `http://host.docker.internal:8080` | publisher URL the wallet (phone) can reach, e.g. `http://<LAN IP>:8080`; forwarded to `/marketplace/claim` so the OID4VCI deeplink is reachable from the phone |
| `BRIDGE_DATASET_DEFAULT` | `home/env/temperature` | fallback `dataset_id` if Merchandise has none |

## Milestones

| ID | Status |
| --- | --- |
| M1: design spec | in review |
| M2: this service + Purchase event → claim API | done |
| M3: PurchaseViewerVC + eth↔did binding | done (`tests/test_marketplace_purchase_vc.py`) |
| M4: `/platform/data?merchandise=<addr>` + tests | done (`tests/test_marketplace_data_lookup.py`) |
| M5: iot-market-ui post-purchase delivery | done (`iot-market-ui/src/routes/purchased/[txHash]/`) |
| M6: hands-on docs | done ([Marketplace VC Bridge](https://www.ertl.jp/iw3ip.github.io/hands-on/marketplace-vc-bridge/)) |

## Running

```bash
docker compose -f infra/docker-compose.yml --profile mv-bridge up --build
```

## Out of scope for v2 MVP

- EIP-712 signed eth_addr ↔ did:jwk binding (production hardening)
- KYC / identity-proofing VCs
- Multi-chain / production RPC
- Auction / price negotiation
