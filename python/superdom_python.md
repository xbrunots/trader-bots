# SuperDOM Python

Este fluxo faz a operacao pelo Python, sem NTSL e sem ProfitDLL.

## Arquivos

- `superdom_python_bot.py`: CLI principal.
- `profit_market_data.py`: ponte de dados Profit via RTD/Excel, DDE e leitura visual do topo do SuperDOM.
- `profit_superdom_ui.py`: automacao da interface do Profit e do SuperDOM.
- `superdom_python_config.example.json`: configuracao inicial.

## Subcomandos

### 1. Preparar o Profit

```powershell
python S:\jocksoft\profit\superdom_python_bot.py prepare
```

Isso faz backup e ajusta os JSONs do perfil do Profit para facilitar a automacao:

- reduz confirmacoes de ordem e zeragem no DOM
- liga ferramentas do SuperDOM
- liga colunas de agressao e saldo quando essas chaves existem no perfil

Se o Profit estiver aberto, feche e abra de novo depois.

### 2. Diagnosticar dados e UI

```powershell
python S:\jocksoft\profit\superdom_python_bot.py diagnose --config S:\jocksoft\profit\superdom_python_config.example.json
```

### 3. Calibrar o SuperDOM

Abra o SuperDOM com o ativo correto. Depois rode:

```powershell
python S:\jocksoft\profit\superdom_python_bot.py calibrate --config S:\jocksoft\profit\superdom_python_config.example.json
```

O script vai pedir 4 pontos:

- campo `Qtd`
- botao `Compra Mercado`
- botao `Venda Mercado`
- botao `Zerar`

Ele salva as coordenadas relativas em `superdom_ui_calibration.json`.

### 4. Rodar paper

```powershell
python S:\jocksoft\profit\superdom_python_bot.py paper --jsonl S:\jocksoft\profit\superdom_sample_feed.jsonl
```

### 5. Rodar live

Por seguranca, o JSON de exemplo vem com `dry_run=true`.

Primeiro rode assim:

```powershell
python S:\jocksoft\profit\superdom_python_bot.py live --config S:\jocksoft\profit\superdom_python_config.example.json
```

Quando o log mostrar que os sinais e as saidas estao coerentes, troque para:

```json
"dry_run": false
```

e rode novamente.

## Observacoes importantes

- O RTD do Profit costuma depender de o ativo estar habilitado em `Exportar em Tempo Real`.
- Se RTD e DDE falharem, o bot tenta a leitura visual do topo do SuperDOM por OCR.
- A fonte visual e mais lenta que RTD/DDE. Quando ela estiver ativa, o bot desacelera o polling automaticamente para estabilizar a OCR.
- O executor trabalha a mercado pelo SuperDOM. Entao use primeiro em simulacao.
- O bot ja aplica stop, alvo, breakeven, trailing, time stop e limite diario localmente no Python.
