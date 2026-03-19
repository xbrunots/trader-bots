# Feed JSONL da Engine SuperDOM

## Objetivo
Permitir replay e paper trading antes de ligar a `ProfitDLL`.

## Formato
Cada linha do arquivo precisa ser um JSON valido.

### Evento de topo de livro
```json
{"type":"book","ts":"2026-03-13T10:00:00.000","bid_price":128900.0,"bid_size":520.0,"ask_price":128905.0,"ask_size":310.0}
```

### Evento de negocio
```json
{"type":"trade","ts":"2026-03-13T10:00:00.200","price":128905.0,"qty":120.0,"side":"buy"}
```

## Campos
- `type`
  - `book` ou `trade`
- `ts`
  - timestamp ISO 8601
- `bid_price`, `bid_size`, `ask_price`, `ask_size`
  - obrigatorios em `book`
- `price`, `qty`, `side`
  - obrigatorios em `trade`
- `side`
  - `buy` ou `sell`

## Como usar
```powershell
python .\superdom_runtime.py --jsonl .\feed.jsonl --save-trades .\closed_trades.jsonl
```

## O que isso resolve
- validar score e regras sem ordem real
- medir payoff
- ver se o setup esta scalpando rapido
- ajustar stop temporal, alvo e score antes de ligar a DLL
