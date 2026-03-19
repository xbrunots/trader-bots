# Engine SuperDOM/DLL

## Objetivo
Sair da aproximacao em candle e entrar em leitura real de microestrutura para scalp repetitivo no `WIN`, com eventos `tick by tick`, topo de livro e book de ofertas.

## O que a Nelogica expoe oficialmente
- `ProfitDLL.dll` entrega Market Data em tempo real e pode integrar roteamento de ordens via OMS.
- Os eventos relevantes para este tipo de engine sao `TNewTradeCallback`, `TTinyBookCallback`, `TOfferBookCallback` e `TPriceBookCallback`.
- O fluxo precisa ser inicializado por uma funcao de bootstrap como `DLLInitialize`, `DLLInitializeLogin` ou `DLLInitializeMarketLogin`, conforme a versao/pacote da DLL, e inscricao em ativo com `SubscribeTicker`.
- Em alto volume, a propria Nelogica recomenda tirar o processamento pesado da thread principal e enfileirar os eventos para outra thread.
- A DLL nao oferece replay do book. Para historico existe `GetHistoryTrades`, mas nao ha replay de livro.

## Desenho da engine
1. `Adapter ProfitDLL`
   - inicializa a DLL
   - autentica
   - faz `SubscribeTicker`
   - faz `SubscribeOfferBook`
   - faz `SubscribePriceBook`
   - joga tudo em filas thread-safe

2. `Normalizacao de eventos`
   - `trade_event`
   - `tiny_book_event`
   - `offer_book_event`
   - `price_book_event`

3. `Feature engine`
   - delta em `250 ms`, `1 s` e `3 s`
   - velocidade do tape
   - desequilibrio do topo
   - desequilibrio por niveis
   - microprice
   - VWAP da sessao
   - EMAs curtissimas do preco
   - absorcao por nivel
   - exaustao por falta de deslocamento
   - reload de fila

4. `Scorer`
   - score de compra
   - score de venda
   - filtros de contexto
   - cooldown
   - bloqueio apos sequencia ruim

5. `Execution`
   - ordem de entrada
   - stop tecnico curto
   - alvo curto
   - stop temporal em segundos
   - bloqueio diario

6. `Observabilidade`
   - log dos sinais
   - log das ordens
   - motivos do score
   - metricas por setup

## Setups que valem a pena no DOM

### 1. Absorcao de continuacao
- Macro alinhada para cima.
- Delta vendedor aparece no pullback.
- O preco nao perde mais que `1 a 3 ticks`.
- O topo vira para compra.
- O book recompra e recarrega na melhor compra.
- Entrada na retomada do negocio agressor comprador.

Espelho para venda:
- Macro para baixo.
- Delta comprador aparece no repique.
- O preco nao sobe mais que `1 a 3 ticks`.
- O topo vira para venda.
- O book recarrega na melhor venda.

### 2. Impulso com fila a favor
- Tape acelera.
- Delta forte na mesma direcao.
- Topo claramente desequilibrado.
- O preco rompe a micro faixa sem ficar longe demais da VWAP/micro EMA.
- Entrada por continuacao curta.

### 3. Exaustao e contra-ataque
- Delta agressor segue forte, mas o preco para de deslocar.
- O lado oposto segura o nivel.
- Surge desequilibrio contrario no topo.
- Entrada pequena, stop curto e saida rapida.

## Regras de risco para o MVP
- Nao tentar `200 trades/dia` no inicio.
- Comecar com `1 setup` e um limite de perda diaria fixo.
- Nao carregar posicao por mais de alguns segundos se o scalp nao andar.
- Bloquear novas entradas apos `3 losses` seguidos.
- Bloquear em horario de liquidez fraca.

## Sequencia de implementacao
1. Conectar e apenas gravar `trades + tiny book + offer book`.
2. Validar carimbo de tempo, throughput e perdas de evento.
3. Rodar engine em `paper mode`, sem ordem real.
4. Salvar score e resultado teorico.
5. So depois ligar roteamento real.

## Arquivos desta primeira etapa
- `superdom_scalp_ntsl.txt`
  - aproximacao em NTSL para 1 minuto
- `superdom_engine_core.py`
  - nucleo do score de microestrutura desacoplado da DLL
- `superdom_runtime.py`
  - paper trading, replay JSONL e validacao do payoff sem ordem real
- `profit_dll_adapter.py`
  - descoberta de caminho, carga da DLL e pontos de encaixe da ProfitDLL
- `superdom_feed_schema.md`
  - formato do feed para replay e teste offline

## Como ligar o core a DLL depois
1. Callback `TNewTradeCallback` vira `TradeEvent`.
2. Callback `TTinyBookCallback` vira `TinyBookEvent`.
3. `TOfferBookCallback` entra para enriquecer absorcao e reload por nivel.
4. O adapter chama `engine.on_trade(...)` e `engine.on_tiny_book(...)`.
5. Quando sair `Signal`, a camada de execucao decide enviar ordem ou apenas logar.

## Limites importantes
- A engine em `Python` serve para prototipar score e logica.
- Para throughput muito alto e execucao real, `C#` costuma ser caminho mais seguro.
- Sem o book historico da DLL, a validacao de absorcao precisa ser feita ao vivo ou com gravacao propria.
