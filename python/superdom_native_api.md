# SuperDOM Native API

Servico HTTP local para operar o projeto sem OCR no caminho principal.

## Subir

Use:

```bat
S:\jocksoft\profit\start_superdom_native_api.bat
```

Ou:

```powershell
python S:\jocksoft\profit\superdom_native_api.py --host 127.0.0.1 --port 8765
```

## Endpoints

`GET /health`

- Retorna status rapido do Profit, SuperDOM, calibracao e estado do feed nativo.

`GET /health?asset=WINJ26&full=1`

- Retorna tambem probes RTD e DDE.

`POST /prepare`

- Ajusta a UI do Profit e habilita os campos nativos do feed no perfil.

`POST /order`

- Payload:

```json
{
  "action": "buy_market",
  "contracts": 1,
  "live": false
}
```

- Acoes aceitas: `buy_market`, `sell_market`, `flatten`
- `live=false` e o padrao seguro
- `live=true` executa no SuperDOM usando a calibracao salva

## Observacao

Se `native_export.native_ready=false`, o gargalo restante ainda e a configuracao de exportacao em tempo real do Profit.
