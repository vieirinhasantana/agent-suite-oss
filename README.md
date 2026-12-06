# agent-suite-oss

Bibliotecas Open Core compartilhadas em Python 3.12+ para construir servidores e clientes de agentes de IA com **MCP**, **A2A**, **AP2**, **Ed25519**, **SQLite Sub-Ledger** e **HTTP 402 (x402)**.

Repositório oficial: https://github.com/vieirinhasantana/agent-suite-oss

## Instalação

```bash
pip install agent-suite-oss
# ou com uv
uv add agent-suite-oss
```

## Uso Rápido

```python
from agent_suite_oss import (
    core_a2a,
    core_ap2,
    core_auth,
    core_ledger,
    core_mcp,
    core_x402,
)
```

*(Em Python, nomes de pacotes importáveis usam underscore: `agent_suite_oss`.)*

## Módulos Incluídos

| Módulo | Responsabilidade |
| :--- | :--- |
| `core_auth` | Chaves locais Ed25519, JWT `EdDSA` e selos de confiança verificáveis |
| `core_ap2` | Mandatos AP2 (`Intent`, `Cart`, `Payment`) com assinatura e encadeamento |
| `core_ledger` | Sub-ledger SQLite em micro-unidades (`1e-6`), idempotência, reservas e recibos |
| `core_a2a` | Agent Card (`/.well-known/agent-card.json`), UUID v7, ciclo de tarefa e webhooks |
| `core_mcp` | Servidor MCP dual-transport (`stdio` + Streamable HTTP) e app FastAPI dual-protocol |
| `core_x402` | Middleware ASGI e cliente `httpx` para `402 Payment Required` |

## Desenvolvimento e Publicação

```bash
uv sync
uv run ruff check src packages tests
uv run pytest -v
uv build
```
