# ProfitDLL

Coloque aqui o pacote oficial da Nelogica referente a `DLL Real Time`.

## Estrutura esperada
- `S:\jocksoft\profit\profitdll\ProfitDLL.dll`
- `S:\jocksoft\profit\profitdll\examples\...`
- `S:\jocksoft\profit\profitdll\headers\...`
- `S:\jocksoft\profit\profitdll\signatures.local.json`

## Arquivo de assinaturas
O hub DLL-first usa `ctypes`, entao ele precisa de um arquivo JSON com:

- assinatura dos exports (`exports`)
- assinatura dos callbacks (`callbacks`)
- argumentos de bootstrap (`bootstrap.args`)

Use [signatures.example.json](S:/jocksoft/profit/profitdll/signatures.example.json) como ponto de partida e copie para:

- `S:\jocksoft\profit\profitdll\signatures.local.json`

Sem esse arquivo, o hub entra em modo bloqueado para execucao oficial sem mouse.

## O que acontece depois
Assim que a DLL estiver nesta pasta:

1. `profit_dll_adapter.py` passa a detectar o arquivo.
2. `superdom_preflight.py` deixa de acusar o bloqueio principal.
3. A proxima etapa e ligar os callbacks reais ao `superdom_engine_core.py`.

## Referencias oficiais
- https://ajuda.nelogica.com.br/hc/pt-br/articles/11166353435035-Introdu%C3%A7%C3%A3o-ao-Produto-DLL-Real-Time
- https://ajuda.nelogica.com.br/hc/pt-br/articles/11166852154267-Execut%C3%A1veis-de-Exemplo-para-a-DLL-Real-Time
- https://ajuda.nelogica.com.br/hc/pt-br/articles/11966404695195-Crie-seu-pr%C3%B3prio-Dashboard-para-An%C3%A1lise-de-Players
