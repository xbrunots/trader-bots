# SuperDOM sem DLL

## Caminho alternativo que funciona hoje
Usar o proprio Profit para executar a estrategia `JOCK_SUPERDOM_SCALP` por `NTSL`, sem `ProfitDLL`.

## O que ja ficou pronto
- Fonte da estrategia em:
  - `C:\Users\xbrun\AppData\Roaming\Nelogica\Profit\Profile\c0bce3afa22d9c0ecafdc79892ed81c2\Strategy\JOCK_SUPERDOM_SCALP.src`
- Executavel compilado em:
  - `C:\Users\xbrun\AppData\Roaming\Nelogica\Profit\Profile\c0bce3afa22d9c0ecafdc79892ed81c2\Strategy\JOCK_SUPERDOM_SCALP.stg`
- Espelhos em `Sent` tambem foram criados.

## Como rodar no Profit
1. Abrir o `ProfitUltra`.
2. Ir em `Automacao de Estrategias`.
3. Selecionar a estrategia `JOCK_SUPERDOM_SCALP`.
4. Usar o ativo atual do mini indice.
   - Na data de `13/03/2026`, o contrato visto no seu ambiente era `WINJ26`.
5. Usar grafico de `1 minuto`.
6. Se a sua versao mostrar o modo `Tick a Tick` ou `Tick a Tick 2.0`, habilitar esse modo.
7. Nao esperar fechamento completo de candle se a automacao da sua versao oferecer essa opcao.
8. Comecar em simulacao.
9. Operar com `1 contrato` no inicio.

## O que esse caminho entrega
- leitura de agressao
- leitura de saldo
- leitura do topo do livro
- pressao compradora e vendedora
- gestao curta de scalp

## O que ele nao entrega
- callbacks externos de book em tempo real fora do Profit
- replay proprio de microestrutura
- engine externa independente do editor do Profit

## Referencias oficiais
- https://ajuda.nelogica.com.br/hc/pt-br/articles/8865257831195-Como-utilizar-a-Automa%C3%A7%C3%A3o-de-Estrat%C3%A9gias
- https://ajuda.nelogica.com.br/hc/pt-br/articles/23969419540379-Modo-de-Execu%C3%A7%C3%A3o-Tick-a-Tick-na-Automa%C3%A7%C3%A3o-2-0
- https://ajuda.nelogica.com.br/hc/pt-br/articles/22403311443595-Crie-estrat%C3%A9gias-utilizando-as-fun%C3%A7%C3%B5es-de-volume-da-NTSL
- https://ajuda.nelogica.com.br/hc/pt-br/articles/9165042993691-Editor-de-Estrat%C3%A9gias-Crie-estrat%C3%A9gias-pr%C3%B3prias-atrav%C3%A9s-do-Profit
