"""Universo do mercado cripto agrupado por tema (setor).

Os setores traduzem as teses de longo prazo (4ª revolução industrial: IA, automação, infraestrutura
física conectada, tokenização de ativos reais, finanças programáveis) em cestas negociáveis.
O bot NÃO confia na narrativa: só aloca no setor cujo preço confirma a tese (momentum ajustado
ao risco). Narrativa sem preço confirmando fica de fora.

`kraken`/`coingecko` são as fontes de histórico. `mint` só é usado no modo on-chain (Jupiter):
lá só dá para negociar o que existe na Solana; o modo real verifica cada mint antes de operar.
"""
from __future__ import annotations

from dataclasses import dataclass

USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOL_MINT = "So11111111111111111111111111111111111111112"


@dataclass(frozen=True)
class Asset:
    symbol: str
    sector: str
    kraken: str | None = None
    coingecko: str | None = None
    mint: str | None = None          # endereço na Solana (para execução via Jupiter)
    decimals: int = 0
    jup_symbol: str | None = None    # símbolo na lista da Jupiter, se diferente (ex.: WBTC)
    tradable: bool = True


Token = Asset  # nome antigo

SECTORS = {
    "reserva_valor": "Reserva de valor (BTC)",
    "plataformas": "Plataformas de contratos inteligentes (camada 1)",
    "escalabilidade": "Escalabilidade (camada 2 e modular)",
    "ia_computacao": "IA, computação e armazenamento descentralizados",
    "depin": "Infraestrutura física descentralizada (IoT, telecom, energia)",
    "defi": "Finanças descentralizadas (troca, crédito, staking)",
    "tokenizacao": "Tokenização de ativos reais e oráculos",
    "pagamentos": "Pagamentos e remessas",
}

ASSETS: tuple[Asset, ...] = (
    Asset("BTC", "reserva_valor", "XBTUSD", "bitcoin", "3NZ9JMVBmGAqocybic2c8LpstvxfpeTm2zJYbUJmXyjJh", 8, "WBTC"),
    Asset("ETH", "plataformas", "ETHUSD", "ethereum", "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs", 8, "WETH"),
    Asset("SOL", "plataformas", "SOLUSD", "solana", SOL_MINT, 9),
    Asset("AVAX", "plataformas", "AVAXUSD", "avalanche-2"),
    Asset("ADA", "plataformas", "ADAUSD", "cardano"),
    Asset("DOT", "plataformas", "DOTUSD", "polkadot"),
    Asset("NEAR", "plataformas", "NEARUSD", "near"),
    Asset("SUI", "plataformas", "SUIUSD", "sui"),
    Asset("APT", "plataformas", "APTUSD", "aptos"),
    Asset("ATOM", "plataformas", "ATOMUSD", "cosmos"),
    Asset("ARB", "escalabilidade", "ARBUSD", "arbitrum"),
    Asset("OP", "escalabilidade", "OPUSD", "optimism"),
    Asset("POL", "escalabilidade", "POLUSD", "polygon-ecosystem-token"),
    Asset("TIA", "escalabilidade", "TIAUSD", "celestia"),
    Asset("TAO", "ia_computacao", "TAOUSD", "bittensor"),
    Asset("FET", "ia_computacao", "FETUSD", "fetch-ai"),
    Asset("RENDER", "ia_computacao", "RENDERUSD", "render-token", "rndrizKT3MK1iimdxRdWabcF7Zg7AR5T4nud4EkHBof", 8),
    Asset("AKT", "ia_computacao", "AKTUSD", "akash-network"),
    Asset("AR", "ia_computacao", "ARUSD", "arweave"),
    Asset("HNT", "depin", "HNTUSD", "helium", "hntyVP6YFm1Hg25TN9WGLqM12b8TQmcknKrdu1oxWux", 8),
    Asset("FIL", "depin", "FILUSD", "filecoin"),
    Asset("UNI", "defi", "UNIUSD", "uniswap"),
    Asset("AAVE", "defi", "AAVEUSD", "aave"),
    Asset("LDO", "defi", "LDOUSD", "lido-dao"),
    Asset("PENDLE", "defi", "PENDLEUSD", "pendle"),
    Asset("INJ", "defi", "INJUSD", "injective-protocol"),
    Asset("JUP", "defi", "JUPUSD", "jupiter-exchange-solana", "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN", 6),
    Asset("ONDO", "tokenizacao", "ONDOUSD", "ondo-finance"),
    Asset("LINK", "tokenizacao", "LINKUSD", "chainlink"),
    Asset("PYTH", "tokenizacao", "PYTHUSD", "pyth-network", "HZ1JovNiVvGrGNiiYvEozEVgZ58xaU3RKwX8eACQBCt3", 6),
    Asset("XRP", "pagamentos", "XRPUSD", "ripple"),
    Asset("XLM", "pagamentos", "XLMUSD", "stellar"),
    Asset("LTC", "pagamentos", "LTCUSD", "litecoin"),
)

TOKENS = ASSETS  # nome antigo
BY_SYMBOL = {a.symbol: a for a in ASSETS}


def tradable(symbols: list[str] | None = None) -> list[Asset]:
    out = [a for a in ASSETS if a.tradable]
    if symbols:
        wanted = {s.upper() for s in symbols}
        out = [a for a in out if a.symbol in wanted or a.symbol == "BTC"]  # BTC sempre: mede o regime
    return out


def onchain(assets: list[Asset]) -> list[Asset]:
    """Subconjunto negociável na Solana via Jupiter."""
    return [a for a in assets if a.mint]
