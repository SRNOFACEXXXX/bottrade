# bottrade

Bot autônomo de trade em tokens da Solana. Ele gira o capital entre **setores** ligados à 4ª revolução
industrial (IA e computação, infraestrutura física/IoT, dados, infraestrutura financeira on-chain e a
própria Solana) e vai para **USDC** quando o mercado vira. Depois que você aprova a estratégia, ele
opera sozinho via Jupiter, com a chave que fica só no seu computador.

> **Riscos, sem rodeio.** Cripto pode cair 50–90%. Backtest não garante nada: o passado não se repete do
> mesmo jeito, e este bot pode perder parte ou todo o saldo. Bugs, falhas de RPC/API, tokens que
> perdem liquidez e golpes existem. Use uma carteira **só para o bot**, com um valor que você aceita perder.
> Nenhum lucro é prometido. Não é recomendação de investimento.

## Como ele decide

| Camada | O que faz |
|---|---|
| **Macro** | Dólar amplo e juros de 10 anos dos EUA (FRED, sem chave). Subindo forte = liquidez global apertando → reduz exposição. |
| **Regime cripto** | BTC acima da média de 100 dias e SOL acima da de 50: exposição cheia. Só um dos dois: metade. Nenhum: 100% USDC. |
| **Setores (micro)** | Momentum de 7/30/90 dias dividido pela volatilidade de cada token. Média por setor; entram os 2 melhores setores com tendência positiva, até 2 tokens em cada. Narrativa sem preço confirmando = fica de fora. |
| **Tamanho** | Peso inverso à volatilidade, controle de volatilidade da carteira (alvo 60%/ano), máx. 30% por token, filtro de liquidez. |
| **Risco** | Stop móvel por ATR (8–25%), 7 dias sem recomprar após stop, perda de 6% no dia bloqueia compras, queda de 30% do pico vende tudo e **para** (kill switch), arquivo `state/STOP` para parar na hora. |
| **Execução real** | Swaps na Jupiter contra USDC. Teto por compra, limite de ordens/dia, impacto de preço máximo, cotação comparada ao preço de referência, transação só é assinada se a carteira do bot for a pagadora, saldos lidos da chain a cada ciclo. |

O universo e os setores ficam em `bottrade/universe.py`; tudo é ajustável em `config.toml`.

## Uso

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[live,dev]"
cp config.example.toml config.toml
pytest -q
```

1. **Backtest com dados reais** (Kraken ~2 anos, fallback CoinGecko; custos e slippage incluídos):
   ```bash
   bottrade backtest --sweep
   ```
   Compare `estrategia` com `segurar_SOL`. Veja as duas metades e a tabela de sensibilidade: se só uma
   combinação de parâmetros funciona, é sorte. O CI do GitHub roda isso em cada PR e publica o relatório.
2. **Simulação ao vivo** (preços reais da Jupiter, dinheiro fictício):
   ```bash
   bottrade paper --capital 500
   ```
3. **Aprovar a estratégia** (obrigatório para o modo real):
   ```bash
   bottrade plan              # mostra o plano, limites, alocação de hoje e o backtest
   bottrade approve <código>  # o código aparece no plano
   ```
   Mudou qualquer parâmetro do `config.toml`? O código muda e você precisa aprovar de novo.
4. **Modo real**: três travas + aprovação:
   - `config.toml`: `[live] enabled = true`
   - `.env` (copie de `.env.example`): `BOTTRADE_LIVE=1`, `SOLANA_KEYPAIR_PATH` (keypair JSON, `chmod 600`) e de preferência um `SOLANA_RPC_URL` privado
   - mande SOL para a carteira do bot (o endereço aparece ao iniciar) e rode:
   ```bash
   bottrade live --once   # um ciclo, para conferir
   bottrade live          # loop contínuo (a cada 5 min)
   ```
   Parar e vender tudo: `touch state/STOP`. Liberar depois de uma parada: `bottrade reset-halt`.
   Estado e histórico: `bottrade status`, `state/live-trades.jsonl`.

Rode num computador/servidor que fique ligado (VPS, Raspberry Pi), dentro de `tmux` ou como serviço.

## Segurança

- A chave nunca sai do seu ambiente: é lida de arquivo/variável local, não vai para log, estado nem git
  (`.gitignore` cobre `.env`, keypairs e `state/`). Arquivo de chave com permissão aberta é recusado.
- HTTP só por HTTPS e só para hosts permitidos (Kraken, CoinGecko, FRED, Jupiter, seu RPC).
- Respostas da API são validadas: mint/valor da cotação, impacto, desvio de preço, pagador da transação.
- Mints conferidos na lista de tokens da Jupiter antes de operar; token que não bate sai do universo.
- Estado salvo de forma atômica com permissão 600.
- Dependências mínimas: `numpy`, `pandas` e `solders` (só no modo real).

## Estrutura

```
bottrade/
  universe.py   setores e tokens (mints)
  data.py       Kraken / CoinGecko / FRED / gerador sintético para testes
  strategy.py   rotação de setores (interface Strategy plugável)
  risk.py       stops, cooldown, perda diária, kill switch
  portfolio.py  carteira, ordens, execução simulada com custos
  backtest.py   motor diário sem olhar o futuro, métricas, sensibilidade
  live.py       preços e swaps Jupiter, RPC Solana, chave
  approval.py   plano + aprovação por código
  trader.py     loop de simulação/real
  cli.py        comandos
```
