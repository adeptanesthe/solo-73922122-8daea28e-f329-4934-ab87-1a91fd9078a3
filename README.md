# 离线 UTXO 钱包：可加费的提币 + 账面成本核算 API

FastAPI + SQLite 实现的离线合成 UTXO 钱包。核心场景：**给待确认的提币加费后，
旧版本仍可能先上链**——API 用“提币单（root）+ 多版本”的单链模型保证旧版先确认时
只花旧版输入、释放新版补进来的币，且其他版本此后不能再结算。

确认后财务可按**确认 txid** 查这笔支出与找零各占多少**账面成本（非负整数分）**：
源币成本人工补录（已花的也能补），找零成本按聪数比例向下取整分摊、自动沿血缘派生，
缺资料只报缺项源币号、提币照常结算，补齐后旧单直接可查。

## 快速开始

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

数据保存在命名卷 `wallet-data` 里的 SQLite 文件（WAL 模式），`docker compose restart`
或重建容器后账本仍在。

本地不用 Docker：

```bash
python3 -m pip install -r requirements.txt
WALLET_DB_PATH=data/wallet.db uvicorn main:app --port 8000
```

测试：

```bash
python3 -m pytest -q                  # 61 项接口/业务规则测试（含 23 项成本核算）
python3 -I scripts/run_smoke.py       # 真实 uvicorn 进程 + 重启 + 旧版先确认 + 成本补录
```

## 数据模型

| 表 | 作用 |
| --- | --- |
| `utxos` | 合成 UTXO；提币确认产生的找零也写入这里（`change_outputs` 记录来源） |
| `utxo_costs` | **源币**的人工取得成本（整数分）；找零不存成本，运行时沿血缘派生。新表为增量迁移，旧 SQLite 卷直接挂载即自动建表 |
| `withdrawals` | 每次提币版本一行；`root_id` 相同视为同一提币单，`version` 递增 |
| `withdrawal_inputs` | 每个版本用了哪些输入，以及 `base` / `topup` 角色 |
| `withdrawal_reservations` | **按 root 占用**：确认前，任一本版用过的输入都归该单占用 |
| `spends` | 已确认花掉的输入（每个 UTXO 只能花一次） |
| `ledger` | 追加式操作流水，`seq` 即入账顺序（成本补录记 `utxo_cost_set`） |

状态机：`pending → confirmed`，或被新版本/其他版本确认时 `pending → superseded`。

## 业务规则

### 金额

- 所有金额为**严格整数聪**（`StrictInt`）；`1.5`、`"100"` 均 422 拒绝。
- 找零 = 输入总额 − 收款额 − 手续费，必须 **为 0 或 ≥ 3 聪**。
- 找零为 1–2 聪时：默认 400 `dust_change`；请求带 `fold_dust=true`
  则把零碎找零并入手续费（响应里的 `merged_dust_sats` 记录并入额）。
- 找零 > 0 必须提供 `change_address`（可沿用上一版）。

### 加费（bump）

`POST /api/withdrawals/{id}/bump`

- 只能对**同一提币单的最新待定版本**加费；旧版本 409 `version_superseded`。
- 收款地址、收款额**固定**，请求里回传不同值会 400 `recipient_locked`（回传相同值仅作校验）。
- 手续费必须 **> 上一版**（`fee_not_above_previous`）且 **≥ `fee_floor_sats`**
  （`fee_below_floor`，下限由本次请求给出）。
- 沿用上一版全部输入；可通过 `topup_utxo_id` **补一枚**当时可用的 UTXO，
  不能重复使用已有输入（`topup_already_used`），也不能占用其他提币单预留的币
  （`utxo_unavailable`）。
- 新版本生成后，上一版标记 `superseded`，但**它用过的输入仍由本单占用**。

### 确认

`POST /api/withdrawals/{id}/confirm`，body `{"txid": "..."}`。

- 登记**任一版本**的确认：
  - 只把**该版本**的输入记入 `spends`；
  - 只按**该版本**的 `change_sats` / `change_address` 生成找零 UTXO；
  - 释放本单内**其他版本**占用的、且未被花掉的输入；
  - 同单其余待定版本标记 `superseded`，不能再结算（409 `root_already_confirmed`）。
- **同版本重复上报幂等**：返回与首次完全一致的结果，不再生成第二份找零；
  若上报的 txid 与首次不一致，409 `confirmation_txid_mismatch`。
- 确认 txid 全局唯一，且不能与已有 UTXO 的 txid 冲突。

### 账面成本（取得成本，单位：非负整数分）

`PUT /api/utxos/{id}/cost`，body `{"cost_cents": N}`

- 只能给人工录入的**源币（synthetic）UTXO** 补成本；找零 UTXO 的成本是派生值，
  手填返回 400 `change_utxo_cost_derived`。
- **已花掉的源币也能补**；首次录入 201；同值重报 200 且返回原结果（`replayed=true`，
  不追加流水）；改值重报 409 `cost_already_set`，原值保留。
- 成本为严格非负整数（`StrictInt` + `ge=0`），浮点 / 负数 / 数字字符串一律 422。

`GET /api/withdrawals/by-txid/{确认txid}/cost`

- **只计实际确认版所花的输入**：同 root 的其他版本（含未确认的加费版）输入不计。
- 找零成本 = `floor(输入总成本 × 找零聪数 ÷ 输入总聪数)`；
  余下成本全部计入支出（即收款 + 矿工费的整体账面成本，矿工费含在内）。
- **找零再花时沿用上笔分得的成本**：解析沿 `change_outputs` 血缘递归，
  只访问相关单据的祖先链，不扫描任何无关提币。
- 缺资料时 `status="incomplete"`，`missing_source_utxo_ids` **只列缺项的源币号**
  （找零会被回溯到祖先源币，绝不报找零号）；提币确认结算完全不受影响。
  补齐成本后直接重查，旧单立即变 `complete`，无需回填任务、无需重扫账本。
- 无该确认 txid 时 404 `confirmation_txid_not_found`。

### 顺序、回滚、持久化

- 每个写操作都在 `BEGIN IMMEDIATE` 事务中完成，进程内串行化；失败整体 `ROLLBACK`，
  不会留下“占了一半币”的中间状态。
- 加费、确认、录入/发起提币都按请求入账顺序生效；`/api/ledger?after_seq=N`
  可按顺序增量拉取流水。
- SQLite WAL + `synchronous=FULL`；进程重启后待定版本、占款、流水全部可继续操作。
- 生产请保持 **单 worker**（compose 已固定 `--workers 1`），因为顺序语义依赖进程内锁。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/utxos` | 录入合成 UTXO |
| GET | `/api/utxos?status=` | 列出 UTXO（available/reserved/spent） |
| GET | `/api/utxos/{id}` | UTXO 详情与占用方 |
| PUT | `/api/utxos/{id}/cost` | 给源币补取得成本（整数分；同值幂等、改值 409） |
| POST | `/api/withdrawals` | 用指定输入发起提币（v1） |
| GET | `/api/withdrawals?root_id=&status=` | 列出提币版本 |
| GET | `/api/withdrawals/{id}` | 版本详情（传 root_id 返回最新版） |
| POST | `/api/withdrawals/{id}/bump` | 加费生成新版本 |
| POST | `/api/withdrawals/{id}/confirm` | 登记确认（幂等） |
| GET | `/api/withdrawals/by-txid/{txid}/cost` | 按确认 txid 查支出/找零账面成本 |
| GET | `/api/roots/{root_id}` | 提币单全部版本 + 当前占款 |
| GET | `/api/ledger?after_seq=&limit=` | 入账顺序流水 |

所有错误统一为 `{"error": {"code": "...", "message": "..."}}`。

## /docs 合成示例

OpenAPI 里每个请求体都内嵌了可直接 “Try it out” 的示例。两段完整走查见 `/docs`
页面顶部的接口描述：

1. 录入两枚 UTXO → 发起 v1 → 加费 v2 补币 → **旧版 v1 先确认** → 重报幂等 →
   用释放的币再发一笔；
2. **先花找零再补成本** → 缺资料只报源币号 → 补录（含同值重报/改值退回/找零拒填）→
   旧单直接查到支出与找零成本（向下取整分摊、找零成本沿血缘结转）。

## 目录

```
wallet/
  app.py       FastAPI 路由、错误处理、/docs 文案
  service.py   业务规则（提币、加费、确认、账面成本分摊与血缘解析）
  db.py        SQLite 连接与 schema（utxo_costs 为增量迁移，旧卷直接可用）
  schemas.py   Pydantic 请求/响应模型（含示例）
tests/test_wallet.py + tests/test_costs.py
scripts/run_smoke.py + scripts/smoke_uvicorn.py
Dockerfile, docker-compose.yml
```
