# bottrade

Bot autônomo de trade para o **mercado cripto inteiro**. Ele lê o momento do mercado (macro dos EUA,
tendência do BTC, largura do mercado, força de cada setor), decide quanto se expor e onde, e opera
sozinho depois que você aprova a estratégia. O **SOL** é só a moeda que você deposita: o bot converte
para onde a estratégia mandar.

> **Riscos, sem rodeio.** Cripto pode cair 50–90%. Backtest não garante nada e este bot pode perder parte
> ou todo o saldo. Bugs, falhas de corretora/API, ativos que perdem liquidez e golpes existem.
> Use só um valor que você aceita perder. Nenhum lucro é prometido. Não é recomendação de investimento.

## Como ele decide

| Camada | O que faz |
|---|---|
| **Macro** | Dólar amplo e juros de 10 anos dos EUA (FRED). Subindo forte = liquidez global apertando → menos exposição. |
| **Regime** | BTC acima da média de 100 dias **e** mais da metade dos ativos acima da média de 50: exposição cheia. Um dos dois: metade. Nenhum: 100% caixa (USDT/USDC). Risco caindo, ele age no mesmo dia; risco subindo, espera o rebalanceamento. |
| **Núcleo** | 40% em BTC/ETH, só quando cada um está acima da sua média de 100 dias. |
| **Setores** | 33 ativos em 8 setores (plataformas, escalabilidade, IA/computação, infraestrutura física, DeFi, tokenização de ativos reais/oráculos, pagamentos). Momentum 7/30/90d ÷ volatilidade; entram os 2 setores mais fortes com tendência positiva, até 2 ativos em cada. Narrativa sem preço confirmando fica de fora. |
| **Tamanho** | Peso inverso à volatilidade, volatilidade-alvo da carteira (60%/ano), máx. 30% por ativo, filtro de liquidez. |
| **Risco** | Stop móvel por ATR (8–25%), 7 dias sem recomprar após stop, perda de 6% no dia bloqueia compras, queda de 30% do pico vende tudo e **para** (kill switch), `state/STOP` para parar na hora. |

`bottrade analise` mostra essa leitura para hoje.

## Onde ele executa (e por quê)

| | Corretora via ccxt (**padrão**) | On-chain Solana via Jupiter |
|---|---|---|
| Universo | o mercado todo (BTC e ETH de verdade, centenas de pares) | só o que existe na Solana (SOL, BTC/ETH embrulhados, JUP, PYTH, RENDER, HNT) |
| Custo | ~0,1% por ordem, livro fundo | 0,3–1% efetivo nos tokens menores |
| Custódia | na corretora (risco de contraparte) | sua carteira |
| Chave | API **só trade spot, sem saque**, restrita por IP | chave privada da carteira do bot |

Escolhi corretora como padrão porque é o único caminho que cobre o mercado cripto inteiro com custo baixo.
Você deposita SOL lá, o bot vende o que não interessa contra USDT e compra o que a estratégia quer.
**O bot nunca saca.** Na Binance ele recusa chave com saque habilitado.

Cada ordem passa por: mercado ativo, teto em USD por compra, limite de ordens/dia, spread máximo,
desvio do preço de referência, mínimos e precisão da corretora, e é **ordem limite IOC** (executa na hora
até um preço-teto; o resto é cancelado). A carteira é sempre lida da corretora/chain, não da memória.

## Passo a passo

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"          # + ".[onchain]" se for usar Jupiter
cp config.example.toml config.toml
pytest -q                        # 29 testes: risco, estratégia, sem olhar o futuro, corretora simulada, Jupiter
```

1. **Backtest com dados reais** (Kraken ~2 anos, fallback CoinGecko; taxa e slippage incluídos):
   `bottrade backtest --sweep` → compare com `segurar_BTC`, `segurar_SOL` e `segurar_CESTA`, olhe as duas
   metades e a tabela de sensibilidade. O CI roda isso em cada PR.
2. **Leitura do mercado hoje:** `bottrade analise`
3. **Simulação com preços reais** (sem chave, dinheiro fictício): `bottrade paper --capital 500`
4. **Testnet da corretora** (opcional, recomendado): `[exchange] sandbox = true` com chave de testnet.
5. **Aprovar:** `bottrade plan` (mostra o plano e o momento do mercado) e `bottrade approve <código>`.
   Mudou o `config.toml`? O código muda e precisa aprovar de novo.
6. **Ligar o modo real:**
   - crie a chave na corretora (trade spot sim, saque NÃO, restrita ao IP) e preencha o `.env` (`chmod 600 .env`)
   - `config.toml`: `[live] enabled = true` e `data_source = "exchange"`; `.env`: `BOTTRADE_LIVE=1`
   - deposite o SOL na corretora
   - `bottrade check` (verifica tudo sem enviar ordem) → `bottrade live --once` → `bottrade live`
   
   Parar e vender tudo: `touch state/STOP`. Liberar depois de uma parada: `bottrade reset-halt`.
   Estado e histórico: `bottrade status`, `state/live-trades.jsonl`.

Rode numa máquina que fique ligada (VPS, Raspberry Pi), em `tmux` ou como serviço.

## Segurança

- Chaves só no seu ambiente (`.env`, ignorado pelo git); nunca vão para log, estado ou commit.
  Keypair com permissão aberta é recusado.
- Chave de corretora sem saque; na Binance isso é verificado e a chave com saque é recusada.
- On-chain: a transação só é assinada se a carteira do bot for a pagadora; mints conferidos na Jupiter.
- HTTP próprio só por HTTPS e para hosts permitidos; a corretora usa o cliente do ccxt.
- Três travas para o modo real + aprovação vinculada ao config; `bottrade check` antes de ligar.

## Estrutura

```
bottrade/
  universe.py   33 ativos em 8 setores
  data.py       Kraken / CoinGecko / corretora / FRED / gerador sintético para testes
  strategy.py   núcleo + rotação de setores + regime + leitura do mercado
  risk.py       stops, cooldown, perda diária, kill switch
  portfolio.py  carteira, ordens, execução simulada com custos
  backtest.py   motor diário sem olhar o futuro, métricas, sensibilidade
  exchange.py   execução por corretora (ccxt) com checagens pré-ordem
  live.py       execução on-chain (Jupiter), RPC Solana, chave
  approval.py   plano + aprovação por código
  trader.py     loop de simulação/real
  cli.py        backtest | analise | paper | plan | approve | check | live | status | reset-halt
```
